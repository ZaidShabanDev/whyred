from pathlib import Path

from whyred.changes import DiffLine, parse_unified_diff

COMPILE_ERROR_DIFF = Path(__file__).parent / "fixtures" / "azure_pipelines" / "compile_error" / "pr.diff"

MODIFIED = """\
diff --git a/src/App.cs b/src/App.cs
index 1111111..2222222 100644
--- a/src/App.cs
+++ b/src/App.cs
@@ -10,3 +10,4 @@ public class App
 one
-two
+TWO
+three
 four
"""


def lines_of(text: str) -> list[DiffLine]:
    [change] = parse_unified_diff(text)
    return [line for hunk in change.hunks for line in hunk.lines]


def test_a_modified_file_has_old_and_new_line_numbers():
    [change] = parse_unified_diff(MODIFIED)

    assert (change.path, change.old_path, change.change_type) == ("src/App.cs", None, "modified")
    assert (change.added, change.removed) == (2, 1)
    assert change.hunks[0].header == "@@ -10,3 +10,4 @@ public class App"
    assert lines_of(MODIFIED) == [
        DiffLine("context", 10, 10, "one"),
        DiffLine("removed", 11, None, "two"),
        DiffLine("added", None, 11, "TWO"),
        DiffLine("added", None, 12, "three"),
        DiffLine("context", 12, 13, "four"),
    ]


def test_crlf_diffs_read_the_same():
    assert parse_unified_diff(MODIFIED.replace("\n", "\r\n")) == parse_unified_diff(MODIFIED)


def test_the_compile_error_pull_request():
    renamed, project = parse_unified_diff(COMPILE_ERROR_DIFF.read_text(encoding="utf-8"))

    assert (renamed.change_type, renamed.old_path, renamed.path) == (
        "renamed",
        "Contoso.Core/Orders/OrderExporter.cs",
        "Contoso.Core/Orders/OrderExportService.cs",
    )
    assert (renamed.added, renamed.removed) == (2, 2)
    lines = [line for hunk in renamed.hunks for line in hunk.lines]
    assert DiffLine("removed", 8, None, "    public class OrderExporter") in lines
    assert DiffLine("added", None, 8, "    public class OrderExportService") in lines
    assert DiffLine("context", 11, 11, "") in lines
    assert (project.change_type, project.path, project.added, project.removed) == (
        "modified",
        "Contoso.Core/Contoso.Core.csproj",
        1,
        1,
    )


def test_an_empty_line_inside_a_hunk_is_context():
    diff = "--- a/x.txt\n+++ b/x.txt\n@@ -1,3 +1,3 @@\n a\n\n-b\n+c\n"

    assert lines_of(diff) == [
        DiffLine("context", 1, 1, "a"),
        DiffLine("context", 2, 2, ""),
        DiffLine("removed", 3, None, "b"),
        DiffLine("added", None, 3, "c"),
    ]


def test_removed_lines_that_look_like_headers_stay_in_the_hunk():
    diff = "--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,1 @@\n--- old comment\n select 1\n"

    [change] = parse_unified_diff(diff)

    assert change.path == "q.sql"
    assert lines_of(diff)[0] == DiffLine("removed", 1, None, "-- old comment")


def test_no_newline_markers_are_skipped():
    diff = "--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n"

    assert lines_of(diff) == [DiffLine("removed", 1, None, "old"), DiffLine("added", None, 1, "new")]


def test_several_hunks_keep_their_own_numbers():
    diff = "--- a/x.txt\n+++ b/x.txt\n@@ -2,1 +2,1 @@\n-a\n+b\n@@ -40,1 +40,2 @@\n c\n+d\n"

    [change] = parse_unified_diff(diff)

    assert [hunk.header for hunk in change.hunks] == ["@@ -2,1 +2,1 @@", "@@ -40,1 +40,2 @@"]
    assert change.hunks[1].lines[-1] == DiffLine("added", None, 41, "d")


def test_added_and_deleted_files():
    diff = (
        "diff --git a/new.cs b/new.cs\nnew file mode 100644\nindex 0000000..1111111\n"
        "--- /dev/null\n+++ b/new.cs\n@@ -0,0 +1,2 @@\n+line 1\n+line 2\n"
        "diff --git a/old.cs b/old.cs\ndeleted file mode 100644\nindex 1111111..0000000\n"
        "--- a/old.cs\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
    )

    added, deleted = parse_unified_diff(diff)

    assert (added.change_type, added.path, added.old_path, added.added) == ("added", "new.cs", None, 2)
    assert (deleted.change_type, deleted.path, deleted.removed) == ("deleted", "old.cs", 1)


def test_a_rename_without_changed_lines():
    diff = "diff --git a/a.cs b/b.cs\nsimilarity index 100%\nrename from a.cs\nrename to b.cs\n"

    [change] = parse_unified_diff(diff)

    assert (change.change_type, change.old_path, change.path, change.hunks) == ("renamed", "a.cs", "b.cs", ())


def test_binary_files_have_no_lines():
    diff = "diff --git a/logo.png b/logo.png\nindex 1111111..2222222 100644\nBinary files a/logo.png and b/logo.png differ\n"

    [change] = parse_unified_diff(diff)

    assert (change.path, change.change_type, change.binary, change.hunks) == ("logo.png", "modified", True, ())


def test_plain_diff_u_with_several_files():
    diff = (
        "--- a/one.txt\t2026-12-01 10:00:00\n+++ b/one.txt\t2026-12-01 10:05:00\n@@ -1 +1 @@\n-a\n+b\n"
        "--- a/two.txt\n+++ b/two.txt\n@@ -1 +1 @@\n-c\n+d\n"
    )

    assert [change.path for change in parse_unified_diff(diff)] == ["one.txt", "two.txt"]


def test_windows_paths_use_forward_slashes():
    [change] = parse_unified_diff("--- a/src\\App.cs\n+++ b/src\\App.cs\n@@ -1 +1 @@\n-a\n+b\n")

    assert change.path == "src/App.cs"


def test_empty_text_has_no_changes():
    assert parse_unified_diff("") == ()
