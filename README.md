# gl — a small GitLab CLI

Single file, Python 3.8+, **no dependencies** (stdlib only). Works with self-hosted GitLab.

## Install

```sh
chmod +x gl.py
ln -s "$PWD/gl.py" ~/.local/bin/gl     # or anywhere on your PATH
```

## Set up (self-hosted)

```sh
gl auth login --hostname https://gitlab.corp.example
# prompts for a personal access token (scope: api)
# corporate TLS CA:     --ca-bundle ~/certs/corp-ca.pem
# SSH host is different: --ssh-host ssh.gitlab.corp.example
gl auth status
```

The config lives in `~/.config/gl/config.json` (mode 600). Several hosts can be set up; the one
matching your repo's `origin` remote is used. Instead of the file you can use environment variables:
`GITLAB_HOST`, `GITLAB_TOKEN`, `GITLAB_CA_BUNDLE`, `GITLAB_INSECURE=1`. `HTTPS_PROXY` is respected.

## Usage

The project comes from the git remote, or from `-R group/subgroup/project`. Add `--json` to any command for raw output.

```sh
gl mr list                       # open MRs in this project
gl mr list -r @me -g             # MRs waiting for your review, across all projects
gl mr create --push --fill       # push the branch, then open an MR (title = last commit)
gl mr view                       # MR for the current branch (or: gl mr view 123 -c)
gl mr diff 123
gl mr approve 123
gl mr merge 123 --squash --auto  # merge when the pipeline succeeds
gl mr checkout 123
gl mr note 123 -m "LGTM"

gl issue list --assignee @me
gl issue create -t "Bug: …" -d "details" -l bug
gl issue close 42

gl ci status                     # latest pipeline on the current branch, with its jobs
gl ci list --ref main
gl ci run --var DEPLOY=1
gl ci retry
gl job log rspec --tail 100      # job by name (latest pipeline) or by id

gl project list --search foo
gl branch list
gl browse mrs

gl api projects/:id/members      # anything else in the REST API (:id = current project)
gl api -X PUT projects/:id -f description="new"
```

Run `gl <command> --help` for all the options.
