# whyred pipeline templates for Azure DevOps Server

Add whyred to a YAML pipeline with a few lines. When a build fails, whyred reads the failed logs, asks the AI
model why, and posts one comment on the pull request (or writes the build summary when there is no PR).
It runs only after a failure, so green builds cost nothing.

| File | Use it when |
|---|---|
| `whyred-job.yml` | the pipeline has jobs only (no `stages:`) |
| `whyred-stage.yml` | the pipeline has stages. A job's `failed()` only sees jobs in its own stage, so stage pipelines need this one. |
| `examples/whyred-template-test.yml` | a small pipeline to test the template, with a job that fails on purpose |

## 1. One-time setup

**Mirror whyred into Azure Repos.** Azure DevOps Server can only use templates from Azure Repos Git
repositories in the same collection, not from GitHub. Import or push this repository into a project, for
example `Tools/whyred`, and tag the versions you approve (`v0.1.0`).

**Agents** (self-hosted, Windows or Linux) need:
- [`uv`](https://docs.astral.sh/uv/) on `PATH` (or pass its full path in the `uv` parameter) and Python 3.11 or newer.
- Access to PyPI, or an internal feed passed as `UV_DEFAULT_INDEX` in the `env` parameter.
- Outbound HTTPS to Amazon Bedrock (`bedrock-runtime.<region>.amazonaws.com`).
- Access to the Azure DevOps Server from inside the network. whyred checks the server's HTTPS certificate
  against the agent's Windows (or Linux) certificate store, so a company CA works when the machine trusts it.
- A plain `http://` server is refused unless you set `allowPlainHttp: true`, because the job token then
  travels unencrypted.
- Behind a proxy that inspects HTTPS, Bedrock calls need the proxy's CA as a `.pem` file: pass
  `AWS_CA_BUNDLE: <path>` in the `env` parameter.

**AWS credentials** for Bedrock: an AWS profile on the agent machine, or secret variables in a variable group
mapped through the `env` parameter (see below). Never put keys in the YAML.

**Permissions.** whyred signs in with the job's own token (`System.AccessToken`, mapped by the template).
The build identity (*Project Collection Build Service* or *{Project} Build Service*) needs on the repository:
**Read** and **Contribute to pull requests**, plus read access to the pipeline's builds. Nothing else: whyred
never pushes code, queues builds or changes settings. Its only writes are its own PR thread and comment.
Inside a pipeline whyred ignores `WHYRED_ADO_*` and reads the server, project and token only from the
read-only predefined variables, so a queue-time variable cannot send the job token to another server.

## 2. Add it to a pipeline

```yaml
resources:
  repositories:
    - repository: whyred
      type: git
      name: Tools/whyred
      ref: refs/tags/v0.1.0

jobs:
  - job: Build
    steps:
      - script: dotnet build
  - template: templates/azure-devops/whyred-job.yml@whyred
    parameters:
      dependsOn: [Build]
      awsRegion: us-west-2
```

With stages, use the stage template and name the stages instead:

```yaml
stages:
  - stage: Build
    jobs:
      - job: Build
        steps:
          - script: dotnet build
  - template: templates/azure-devops/whyred-stage.yml@whyred
    parameters:
      dependsOn: [Build]
```

PR comments need a **Build validation** branch policy that runs the pipeline on pull requests; Azure Repos
YAML has no PR trigger. Without a PR, the explanation goes to the run's **Extensions** tab.

**Secret AWS keys from a variable group** (secrets are not passed to scripts unless mapped):

```yaml
variables:
  - group: whyred-aws # holds AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY as secrets

jobs:
  - template: templates/azure-devops/whyred-job.yml@whyred
    parameters:
      dependsOn: [Build]
      awsRegion: us-west-2
      env:
        AWS_ACCESS_KEY_ID: $(AWS_ACCESS_KEY_ID)
        AWS_SECRET_ACCESS_KEY: $(AWS_SECRET_ACCESS_KEY)
```

## 3. Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `dependsOn` | (required) | job names (job template) or stage names (stage template) whose failure whyred explains |
| `condition` | `failed()` | job template only: when the job runs |
| `jobName` / `stageName` | `whyred` | the name, if `whyred` is already used |
| `whyredRepository` | `whyred` | alias of the whyred repository in `resources.repositories` |
| `pool` | the pipeline's pool | a pool name, or a mapping with `name` and `demands` |
| `timeoutInMinutes` | `15` | job timeout |
| `provider` | `bedrock` | `bedrock` or `anthropic` (then map `ANTHROPIC_API_KEY` through `env`) |
| `modelId` | whyred's default | model ID, e.g. a `us.` or `eu.` Bedrock inference profile |
| `awsRegion` | not set | `AWS_REGION` for Bedrock; leave empty if the agent's AWS profile sets it |
| `maxToolCalls`, `maxLogBytes`, `timeoutSeconds`, `maxTotalTokens`, `maxDownloadBytes` | whyred's defaults | the agent's cost and time limits (see `.env.example`) |
| `env` | `{}` | extra environment variables for whyred (secrets, `UV_DEFAULT_INDEX`, proxy settings) |
| `dryRun` | `false` | `true` prints the comment in the job log and writes nothing |
| `allowPlainHttp` | `false` | `true` allows an `http://` server (the job token is sent unencrypted) |
| `uv` | `uv` | the command that starts uv |

## 4. What the job does

1. Checks out only whyred's code (depth 1) into `$(Pipeline.Workspace)/whyred`. The PR's files are read
   through the REST API, never from a checkout.
2. Runs `uv run --locked --no-dev --all-extras whyred run` with a `script` step (cmd.exe on Windows, bash on Linux).
3. The step never turns red because of whyred itself: a problem becomes a warning and an orange step, and
   the job has `continueOnError: true`. The build's own failure stays the only red one.
4. Inside a pipeline whyred never reads a `.env` file, so a `.env` in the PR's code cannot change its settings.

## 5. First test

1. Copy `examples/whyred-template-test.yml` into a test repository, fix `name:` and `pool:`, and create a pipeline from it.
2. Run it with `dryRun: true`: the `whyred run` step prints the comment it would post.
3. Set `dryRun: false`, add a Build validation policy, open a PR, and check that the comment appears and that a re-run updates it.
