# AGF v2 Installation, Startup & Usage

## 1. Prerequisites
- macOS Apple Silicon (verified on M1 Pro), Python >=3.12, Swift 5.9 / Xcode.
- Ollama running on `http://127.0.0.1:11434` (`qwen3.5:9b-q4_K_M`, `qwen3:14b`, `deepseek-coder-v2:16b`).
- OmniRoute running on `http://127.0.0.1:20128`.
- `codex` CLI (`0.149.1`) and `opencode` CLI (`2.4.1`, configured via `~/.config/opencode/opencode.json`).

## 2. CLI Commands (`~/.local/bin/agf-governed`)
- Create mission: `agf-governed mission create --state-dir ~/.agf-orchestrator --objective "..." --repository /path/to/repo --allowed-path src/app.py --criterion "pytest passes" --json`
- Check router & services: `agf-governed router status --state-dir ~/.agf-orchestrator --json`
- Export Antigravity handoff: `agf-governed handoff export --state-dir ~/.agf-orchestrator --mission-id <id> --json`
- Import Antigravity result: `agf-governed handoff import --state-dir ~/.agf-orchestrator --mission-id <id> --result-file result.json --json`

## 3. AGF Desktop
- Build & sign: `cd "$AGF_DESKTOP_ROOT/macos/AGFDesktop" && ./build-app.sh`
- Installed bundle: `~/Applications/AGF Desktop.app` (v0.2.0).
- Switch to **AGF v2 Platform** tab inside the app to create missions, inspect providers/quotas/`0.00 €` policy, view Git branches/worktrees, and copy Antigravity `/goal` prompts.
