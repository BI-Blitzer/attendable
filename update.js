// One command, because Pinokio goes on to the next step when a step fails.
// The backup comes first; --no-sync keeps that step from installing anything.
// "uv sync" can rewrite uv.lock, and "git pull" refuses to overwrite a changed file, so undo that first.
// The text after echo is read by cmd on Windows and by bash elsewhere: no quotes or special characters.
module.exports = {
  run: [
    { method: "shell.run", params: { message: "uv run --no-sync python scripts/backup.py --auto && git restore uv.lock && git pull && uv sync && uv run python main.py db init || echo UPDATE DID NOT FINISH. The lines above say why. Fix that, then click Update again." } },
  ]
}
