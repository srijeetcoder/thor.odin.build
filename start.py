#!/usr/bin/env python3
"""Odin online starter: import the AI, fetch llama.cpp + model, serve.
Runs by itself on Render/Railway/Fly/VPS - nothing to type."""
import argparse, os
os.environ.setdefault("ODIN_ENV", "production")
os.environ.setdefault("ODIN_NO_AUTO_SETUP", "1")
from odin import cli

TOPIC = os.environ.get("ODIN_TOPIC", "offline-exam-doubt-solver")
if not (cli.HOME / "topics" / TOPIC / "project.json").is_file():
    cli.import_ai("ai.odin", force=True)
try:
    cli.cmd_setup(argparse.Namespace(check=False, all=False, essential=True,
                                     yes=True, dry_run=False))
except Exception as e:
    print("setup note:", e)
cfg = cli.load_config(); cfg["topic"] = TOPIC
model = cli.model_by_name(cfg.get("model", "")) or cli.MODELS[0]
path = cli.HOME / "models" / model["file"]
if not path.is_file():
    _, path = cli.download_or_fallback(model)
cfg["model_path"] = str(path); cli.save_config(cfg)
print(f"Odin online: {TOPIC} on port {os.environ.get('PORT', '8765')} (health: /health)")
cli.cmd_serve(argparse.Namespace(port=None, host="0.0.0.0", topic=TOPIC,
                                 api_key="", require_key=True))
