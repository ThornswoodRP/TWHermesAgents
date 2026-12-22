"""tw-claude-check's half that runs in Hermes's own Python (claude_code.py).

It reads one JSON line on stdin, {"provider", "model", "turn"}, asks the
add-on for the plan's limits, which asks the model nothing, and with "turn"
sends one short question, as a Bot's turn is sent. It prints one JSON line:
{"usage": [...], "usage_error", "reply", "model", "turn_error"}. HERMES_HOME
is the check's own scratch home, so no Bot's profile is read. No token is in
anything it prints: the add-on never holds one.
"""

import json
import sys


def main() -> int:
    ask = json.loads(sys.stdin.readline())
    out = {"usage": [], "usage_error": None, "reply": None, "model": None, "turn_error": None}
    from providers import get_provider_profile
    snapshot = get_provider_profile(ask["provider"]).fetch_account_usage()
    out["usage_error"] = snapshot.unavailable_reason
    for w in snapshot.windows:
        used = "unknown" if w.used_percent is None else f"{w.used_percent:.0f}% used"
        out["usage"].append(f"{w.label} {used}")
    if ask["turn"]:
        from agent.auxiliary_client import resolve_provider_client
        client, model = resolve_provider_client(ask["provider"], model=ask["model"])
        try:
            r = client.chat.completions.create(model=model, max_tokens=2000, messages=[
                {"role": "system", "content": "You answer a connection check."},
                {"role": "user", "content": "Answer with the one word READY."}])
            out["reply"], out["model"] = (r.choices[0].message.content or "").strip()[:200], r.model
        except Exception as e:  # said to whoever runs the check, which then fails
            out["turn_error"] = f"{type(e).__name__}: {e}"[:600]
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
