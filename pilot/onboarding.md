# Maxcode Pilot Quick-Start Guide

Welcome to the Maxcode pilot. Setup takes about 10–15 minutes.

---

## 1. Install Maxcode

**On Mac (Apple Silicon):**
```sh
brew install maxcode
```

**On Ubuntu 24.04 / 26.04:**
```sh
sudo apt install ./maxcode_0.1.0_arm64.deb   # or amd64 on Intel/AMD
```

*(During solo Phase 1 from a checkout, you can run `.venv/bin/harness` directly.)*

---

## 2. Check Your Machine

```sh
harness doctor
harness sandbox check
```

Make sure both commands report your OS sandbox as working.
- **Mac tip:** Keep test repos outside `Desktop` or `Documents` (e.g., `~/code/`) so macOS privacy popups don't block background runs.

---

## 3. Connect an AI Account or Key

Pick whichever path you're testing:
- **API key (built-in agent):**
  ```sh
  harness auth add-key --provider anthropic   # or openai
  ```
- **Codex CLI or Claude Code:** Make sure `codex login status` or `claude --version` already works on your machine. Maxcode never reads their saved tokens.

---

## 4. Run a Real Coding Task

1. Set up your project once (creates a single `maxcode.json`, never touches your shell):
   ```sh
   harness init /path/to/your/repo
   ```
2. Submit a task with a check command (`contract.json`, e.g. `{"checks":[{"id":"tests","argv":["pytest"]}]}`):
   ```sh
   harness run --fixture agent \
     --repository /path/to/your/repo \
     --task "Fix the failing date parser test" \
     --contract /path/to/contract.json \
     --idempotency-key my-task-1
   ```
3. Check progress or reconnect anytime — even after closing your terminal:
   ```sh
   harness status TASK_ID
   harness attach TASK_ID --wait-seconds 5
   ```
4. Review, verify, accept, and export when done:
   ```sh
   harness diff TASK_ID
   harness verify TASK_ID
   harness accept TASK_ID --candidate CANDIDATE_ID
   harness export TASK_ID --to /path/to/new-export-dir
   ```

Your original Git repo stays untouched until you export/apply the accepted patch.

---

## 5. Log Each Task (10 seconds)

Log your setup once:
```sh
.venv/bin/python pilot/tracker.py setup \
  --log pilot-log.jsonl --tester you --os macos --minutes 8
```

Log each finished task (both `baseline` and `maxcode`):
```sh
.venv/bin/python pilot/tracker.py task \
  --log pilot-log.jsonl --tester you --phase solo --workflow maxcode \
  --task-id fix-parser --interrupted --resume-seconds 12 --rebuild-steps 0 \
  --outcome accepted --voluntary-repeat
```

See your live scorecard anytime:
```sh
.venv/bin/python pilot/tracker.py report --log pilot-log.jsonl
```

---

## Clean Uninstall (If Needed)

Uninstalling Maxcode never deletes your Git repos. To remove Maxcode's saved state cleanly:
```sh
harness state remove          # preview first (deletes nothing)
harness state remove --apply  # deletes only Maxcode-owned state
```
