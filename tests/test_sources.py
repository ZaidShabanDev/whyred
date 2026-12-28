from pathlib import Path

import pytest

from whyred.sources import (
    MAX_FILE_BYTES,
    FolderSourceFiles,
    SourceFileError,
    clean_repo_path,
    is_secret_file,
    read_source_file,
)

REPO = Path(__file__).parent / "fixtures" / "azure_pipelines" / "compile_error" / "repo"
CONTROLLER = "Contoso.Web/Controllers/OrderController.cs"


@pytest.mark.parametrize(
    "raw, clean",
    [
        (CONTROLLER, CONTROLLER),
        ("Contoso.Web\\Controllers\\OrderController.cs", CONTROLLER),
        (f"  './{CONTROLLER}'  ", CONTROLLER),
        (f'"{CONTROLLER}"', CONTROLLER),
        ("src//App/./Program.cs", "src/App/Program.cs"),
        (f"C:\\agent\\_work\\1\\s\\{CONTROLLER}", CONTROLLER),
        (f"D:\\a\\_work\\12\\s\\{CONTROLLER}", CONTROLLER),
        (f"/home/vsts/work/1/s/{CONTROLLER}", CONTROLLER),
        (".gitignore", ".gitignore"),
        ("Contoso.Web/Web.config", "Contoso.Web/Web.config"),
    ],
)
def test_clean_repo_path_accepts_repository_paths(raw, clean):
    assert clean_repo_path(raw) == clean


@pytest.mark.parametrize(
    "raw, reason",
    [
        ("", "the path is empty"),
        ("./", "the path is empty"),
        ("../secrets.txt", "'..' is not allowed"),
        ("src/../../x.cs", "'..' is not allowed"),
        (".git/config", "does not read the .git folder"),
        ("sub/.GIT/HEAD", "does not read the .git folder"),
        ("C:\\Windows\\win.ini", "absolute path outside the build's sources folder"),
        ("/etc/passwd", "absolute path outside the build's sources folder"),
        ("src/file.cs:stream", "':' is not allowed"),
        ("src/a\0.cs", "NUL character"),
        ("certs/signing.pfx", "key or secret files"),
        ("keys/App.SNK", "key or secret files"),
        (".env", "key or secret files"),
        ("deploy/.env.production", "key or secret files"),
        ("home/.ssh/id_rsa", "key or secret files"),
        (".npmrc", "key or secret files"),
        ("infra/terraform.tfstate", "key or secret files"),
        ("infra/terraform.tfstate.backup", "key or secret files"),
        ("Functions/local.settings.json", "key or secret files"),
        ("Contoso.Web/secrets.json", "key or secret files"),
        ("Properties/PublishProfiles/Test.pubxml.user", "key or secret files"),
        ("home/.ssh/id_rsa.", "ends in '.' or a space"),
        ("home/.ssh/id_rsa .", "ends in '.' or a space"),
        ("certs/signing.pfx ", "key or secret files"),
        (".git./config", "ends in '.' or a space"),
        ("src/.git /HEAD", "ends in '.' or a space"),
        ("src/.../x.cs", "ends in '.' or a space"),
    ],
)
def test_clean_repo_path_rejects_unsafe_paths(raw, reason):
    with pytest.raises(SourceFileError, match=reason.replace(".", r"\.").replace("(", r"\(")):
        clean_repo_path(raw)


@pytest.mark.parametrize("name", ["id_rsa.", "ID_RSA. .", ".env.", "signing.pfx ", "deploy/.npmrc..."])
def test_secret_file_names_with_trailing_dots_or_spaces_are_still_secret(name):
    assert is_secret_file(name)


def test_read_source_file_returns_redacted_lines():
    source = read_source_file(FolderSourceFiles(REPO), CONTROLLER)

    assert source.path == CONTROLLER
    assert len(source.lines) == 34
    assert source.lines[28] == "            var exporter = new OrderExporter(_db);"


def test_read_source_file_handles_crlf_bom_and_secrets(tmp_path):
    secret = "Server=db01;Database=Orders;User Id=sa;Password=Fake-Passw0rd!2026;"
    (tmp_path / "Web.config").write_bytes(
        b"\xef\xbb\xbf<configuration>\r\n" + f'  <add connectionString="{secret}" />\r\n'.encode() + b"</configuration>\r\n"
    )

    source = read_source_file(FolderSourceFiles(tmp_path), "Web.config")

    assert source.lines[0] == "<configuration>"
    assert len(source.lines) == 3
    assert "Fake-Passw0rd!2026" not in "\n".join(source.lines)
    assert "[REDACTED" in source.lines[1]


def test_an_empty_file_has_no_lines(tmp_path):
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")

    assert read_source_file(FolderSourceFiles(tmp_path), "empty.txt").lines == ()


def test_a_missing_file_says_where_to_look():
    with pytest.raises(SourceFileError, match="does not exist at this commit.*get_pr_diff"):
        read_source_file(FolderSourceFiles(REPO), "Contoso.Web/Missing.cs")


def test_no_repository_files_means_no_reading():
    with pytest.raises(SourceFileError, match="no repository files are available"):
        read_source_file(None, CONTROLLER)


def test_binary_files_are_not_read(tmp_path):
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0")

    with pytest.raises(SourceFileError, match="binary file"):
        read_source_file(FolderSourceFiles(tmp_path), "logo.png")


def test_large_files_are_not_read(tmp_path):
    (tmp_path / "big.txt").write_bytes(b"x" * (MAX_FILE_BYTES + 1))

    with pytest.raises(SourceFileError, match=f"reads files up to {MAX_FILE_BYTES} bytes"):
        read_source_file(FolderSourceFiles(tmp_path), "big.txt")


def test_folder_sources_never_leave_the_folder(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    sources = FolderSourceFiles(repo)

    assert sources.read("../outside.txt", MAX_FILE_BYTES) is None
    assert sources.read(str(tmp_path / "outside.txt"), MAX_FILE_BYTES) is None


def test_folders_are_not_files():
    assert FolderSourceFiles(REPO).read("Contoso.Web", MAX_FILE_BYTES) is None
