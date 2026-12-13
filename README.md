# code-health

An **opinioned** repository structure and code-health checker managed with `uv`.

This tool enforces a fixed set of opinionated structural, readability, comment, duplication, dependency, document, and optional GTK/Blueprint rules across the whole working tree, plus explicit `[custom-checks.<name>]` project extensions. It is distributed from GitHub rather than PyPI.

## Installation

Install from a pinned commit over SSH using `uv`:

```sh
uv add --dev "code-health @ git+ssh://git@github.com/<owner>/code-health.git@<commit-sha>"
```

## Usage

```sh
uv run code-health check
uv run code-health list
uv run code-health check --allow-custom-checks
```

## License

MIT — see [LICENSE](LICENSE).
