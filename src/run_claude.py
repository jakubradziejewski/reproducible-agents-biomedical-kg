"""Run one Claude model through Claude Code in headless mode (`claude -p`), log like run_experiments.py.

Same questions, conditions, system prompts and MCP server (src/mcp_server.py) as
run_experiments.py, and the records have the same fields. The agent loop is Claude Code's
own, not agent.py, so this is a separate setup, not one more model in the same loop:
no temperature, no seed, no format reminder, and the token counts include Claude Code's
own overhead and prompt caching. The `claude` command must be logged in with a
subscription; an API key is refused.

Example (from the repo root):
    uv run python src/run_claude.py --model haiku --reps 10 \
        --conditions baseline,t2css,cygnet,t2css_cygnet
"""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from evaluate import score_final_answer, sig
from prompt import SYSTEM_PROMPT
from run_experiments import CONDITIONS, final_query, load_t2css_prompts, summarize

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "mcp__hetionet__"
TOOLS = [PREFIX + "get_graph_schema", PREFIX + "run_cypher"]
TIMEOUT_S = 600
MAX_INFRA_IN_A_ROW = 3  # then something is broken for good: stop instead of using up the subscription
# Parts of the messages Claude Code shows when the subscription (or paid extra usage) runs out
LIMIT_WORDS = ("hit your", "you've reached your", "limit reached", "usage limit", "rate limit",
               "spend limit", "out of usage", "out of extra usage", "usage credits",
               "usage allocation", "shared budget")


class StopAll(RuntimeError):
    """A problem that would fail every next run too (subscription limit, login)."""


def is_limit_message(text):
    return any(words in str(text).lower() for words in LIMIT_WORDS)


def claude_env():
    """Environment for `claude -p`: no API keys, nothing from a parent Claude Code session."""
    keep = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN")  # where the subscription login lives
    drop = ("ANTHROPIC_", "CLAUDE", "MCP_", "LLM_", "MAX_THINKING_TOKENS", "DISABLE_PROMPT_CACHING")
    env = {name: value for name, value in os.environ.items()
           if name in keep or not name.startswith(drop)}
    # no CLAUDE.md files or auto memory from this computer in the model's context
    env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def write_mcp_config(path, cygnet):
    """The same server agent.py starts, run from the repo root."""
    server = f"cd {shlex.quote(str(ROOT))} && exec {shlex.quote(sys.executable)} src/mcp_server.py"
    if cygnet:
        server += " --cygnet-validation"
    config = {"mcpServers": {"hetionet": {"command": "bash", "args": ["-c", server]}}}
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")


def claude_command(question, system_prompt, mcp_config, model, max_turns):
    return [
        "claude", "-p", question,
        "--system-prompt", system_prompt,
        "--mcp-config", str(Path(mcp_config).resolve()), "--strict-mcp-config",
        "--tools", "",
        "--allowedTools", ",".join(TOOLS),
        "--model", model,
        "--max-turns", str(max_turns),
        "--output-format", "stream-json", "--verbose",
        "--no-session-persistence", "--disable-slash-commands",
        "--setting-sources", "",
    ]


def run_claude(cmd, raw_path):
    """Run `claude -p` in a new empty directory. The raw stream-json output goes to raw_path,
    anything on stderr next to it."""
    workdir = tempfile.mkdtemp(prefix="claude_run_")
    t0 = time.time()
    try:
        with open(raw_path, "w", encoding="utf-8") as raw:
            proc = subprocess.run(cmd, cwd=workdir, env=claude_env(), stdin=subprocess.DEVNULL,
                                  stdout=raw, stderr=subprocess.PIPE, text=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"claude -p timed out after {TIMEOUT_S} s") from None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    stderr = proc.stderr.strip()
    if stderr:
        raw_path.with_suffix(".stderr.txt").write_text(stderr + "\n", encoding="utf-8")
    if proc.returncode != 0 and raw_path.stat().st_size == 0:
        # claude did not even start (bad option, no login, ...): every next run would fail too
        raise StopAll(f"claude exited with code {proc.returncode} and no output: {stderr[-500:]}")
    return proc.returncode, stderr, round(time.time() - t0, 2)


def input_tokens(usage):
    """Anthropic usage splits the prompt into uncached, cache-write and cache-read tokens."""
    return sum(usage.get(key) or 0 for key in
               ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))


def tool_result(block):
    """Same rules as agent._tool_result: JSON text -> dict, a failed call -> {"error": ...}."""
    content = block.get("content")
    if isinstance(content, list):
        text = "\n".join(item.get("text", "") for item in content if item.get("type") == "text")
    else:
        text = content or ""
    if block.get("is_error"):
        return {"error": text or "MCP tool call failed."}
    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        return {"text": text}
    return result if isinstance(result, dict) else {"text": text}


def record_from_stream(text, q):
    """Turn the stream-json output of one run into the fields agent.py and run_experiments.py log."""
    init, result, limit, broken = None, None, None, None
    turns, steps, calls = {}, [], {}
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            init = event
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            if info.get("status") == "rejected":
                limit = f"subscription limit reached ({info.get('rateLimitType')})"
            if info.get("isUsingOverage"):
                limit = "the run used paid extra usage beyond the subscription (isUsingOverage)"
        elif kind == "assistant" and not event.get("parent_tool_use_id"):
            if event.get("error") in ("rate_limit", "billing_error", "authentication_failed"):
                limit = f"claude reported {event['error']}"
            message = event["message"]
            if message.get("model") == "<synthetic>":  # error text written by Claude Code itself
                text = " ".join(b.get("text", "") for b in message.get("content") or [] if b.get("type") == "text")
                if is_limit_message(text):
                    limit = text
                continue
            # One model reply can come as several events (thinking, text, each tool call),
            # all with the same message id: one id = one model turn.
            turn = turns.get(message["id"])
            if turn is None:
                # Per-reply output tokens are not final in these events, so they stay None;
                # the run totals come from the result event.
                turn = {"turn": len(turns) + 1, "prompt_tokens": input_tokens(message.get("usage") or {}),
                        "completion_tokens": None, "total_tokens": None, "tool_calls": []}
                turns[message["id"]] = turn
            for block in message.get("content") or []:
                if block.get("type") != "tool_use":
                    continue
                name = block["name"].removeprefix(PREFIX)
                arguments = block.get("input") or {}
                step = {"tool": name, "arguments": arguments,
                        "cypher": arguments.get("query") if name == "run_cypher" else None,
                        "result": {"error": "No tool result in the output."}}
                turn["tool_calls"].append(name)
                steps.append(step)
                calls[block["id"]] = step
        elif kind == "user":
            content = event.get("message", {}).get("content")
            for block in content if isinstance(content, list) else []:
                step = calls.get(block.get("tool_use_id"))
                if block.get("type") == "tool_result" and step is not None:
                    step["result"] = tool_result(block)
                    # the MCP connection itself failed (in agent.py this is an exception)
                    if block.get("is_error") and "MCP error -" in step["result"].get("error", ""):
                        broken = step["result"]["error"][:300]
                    validation = step["result"].pop("_cygnet_validation", None)
                    if validation is not None:
                        step["validation"] = validation
        elif kind == "result":
            result = event

    if limit:
        raise StopAll(limit)
    if init is None:
        raise RuntimeError("no init event: claude did not start")
    if init.get("apiKeySource") != "none":
        raise StopAll(f"claude is not using the subscription login (apiKeySource={init.get('apiKeySource')})")
    if sorted(init.get("tools") or []) != sorted(TOOLS):
        raise RuntimeError(f"the model sees other tools than the two from mcp_server.py: {init.get('tools')}")
    servers = [(server.get("name"), server.get("status")) for server in init.get("mcp_servers") or []]
    if servers != [("hetionet", "connected")]:
        raise RuntimeError(f"MCP servers are not just hetionet, connected: {servers}")
    if init.get("slash_commands") or init.get("skills"):
        raise RuntimeError("claude loaded slash commands or skills")
    if result is None:
        raise RuntimeError("no result event: the run did not finish")
    if result.get("permission_denials"):
        raise RuntimeError(f"tool calls were denied: {json.dumps(result['permission_denials'])[:300]}")
    if broken:
        raise RuntimeError(f"tool call failed in the MCP connection: {broken}")
    subtype = result.get("subtype")
    if subtype not in ("success", "error_max_turns") or (subtype == "success" and result.get("is_error")):
        message = str(result.get("result") or result.get("errors") or subtype)
        if result.get("api_error_status") in (401, 429) or is_limit_message(message):
            raise StopAll(message)
        raise RuntimeError(f"{subtype}: {message}")

    if subtype == "error_max_turns":  # tools of the last allowed turn ran, then the loop stopped
        final_answer, stop_reason = None, "max_model_turns"
    else:
        final_answer = result.get("result")
        stop_reason = "final_answer" if final_answer else "empty_model_response"
    usage = result.get("usage") or {}
    prompt_tokens = input_tokens(usage)
    completion_tokens = usage.get("output_tokens") or 0
    rec = {
        "model_id": init.get("model"),
        "steps": steps,
        "final_answer": final_answer,
        "tokens": prompt_tokens + completion_tokens,
        "seed_used": False,  # Claude Code takes no seed (and no temperature)
        "model_turns": len(turns),
        "turn_usage": list(turns.values()),
        "format_repairs": 0,  # there is no format reminder in Claude Code's loop, so never sent
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "stop_reason": stop_reason,
        "n_steps": len(steps),
    }
    rec["final_cypher"] = final_query(rec)
    answer_rows, metrics = score_final_answer(final_answer, q["gold_result"], q["ordered"], q["trap"])
    rec["pred_rows"] = answer_rows[:200]
    rec.update(metrics)
    rec["result_sig"] = sig(answer_rows, q["ordered"])
    # Claude-only fields
    rec["claude_version"] = init.get("claude_code_version")
    rec["claude_plugins"] = [plugin.get("name") for plugin in init.get("plugins") or []]  # built in
    rec["claude_subtype"] = subtype
    # Claude Code's own counter: 1 + number of tool results (limit + 1 after error_max_turns),
    # so it is not model_turns
    rec["claude_num_turns"] = result.get("num_turns")
    rec["claude_usage"] = {
        "input_tokens": usage.get("input_tokens"),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "thinking_tokens": (usage.get("output_tokens_details") or {}).get("thinking_tokens"),
    }
    rec["claude_model_usage"] = result.get("modelUsage")  # all calls Claude Code made, per model
    rec["claude_cost_usd"] = result.get("total_cost_usd")  # Claude Code's estimate at API prices
    return rec


def run_key(rec):
    return (rec["condition"], rec["model"], rec.get("t2css_variant"), rec.get("t2css_k"),
            rec["qid"], rec["rep"])


def read_log(path):
    """Records already in the log. A last line cut off by a killed run is removed first."""
    if not os.path.exists(path):
        return []
    with open(path, "rb") as file:
        data = file.read()
    if not data.endswith(b"\n"):
        with open(path, "r+b") as file:
            file.truncate(data.rfind(b"\n") + 1)
    return [json.loads(line) for line in data.split(b"\n")[:-1] if line.strip()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, help="model for `claude --model`, e.g. haiku")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--only", default="", help="comma-separated question ids, e.g. q01,q03")
    ap.add_argument("--max-steps", type=int, default=6,
                    help="model turns per run, passed as `claude --max-turns`")
    ap.add_argument("--conditions", default="baseline",
                    help="comma-separated conditions: " + ", ".join(CONDITIONS))
    ap.add_argument("--t2css-file", default="data/t2css_context.jsonl",
                    help="prompts written by src/t2css.py (use --k there for another top-k)")
    ap.add_argument("--t2css-variant", default="s4_filtered",
                    help="prompt variant from the T2CSS file: s1_question_only, s2_rules, "
                         "s3_schema, s4_schema_rules, s4_filtered")
    ap.add_argument("--out", default="",
                    help="append to this log and skip runs already in it without an infra error; "
                         "run the same command again to resume")
    args = ap.parse_args()

    condition_names = [name.strip() for name in args.conditions.split(",")]
    unknown_conditions = sorted(set(condition_names) - CONDITIONS.keys())
    if unknown_conditions:
        ap.error(f"unknown condition(s): {', '.join(unknown_conditions)}")
    if len(condition_names) != len(set(condition_names)):
        ap.error("conditions must not be repeated")
    if args.reps < 1 or args.max_steps < 1:
        ap.error("--reps and --max-steps must be at least 1")
    if shutil.which("claude") is None:
        ap.error("the `claude` command is not on PATH")
    questions = [json.loads(line) for line in open("data/questions.jsonl", encoding="utf-8")]
    if args.only:
        keep = set(args.only.split(","))
        questions = [q for q in questions if q["id"] in keep]
    if not questions:
        ap.error("no questions selected")
    t2css_prompts, t2css_k = (
        load_t2css_prompts(questions, args.t2css_file, args.t2css_variant)
        if any(CONDITIONS[name]["t2css"] for name in condition_names)
        else ({}, None)
    )
    model = args.model if args.model.startswith("claude") else f"claude-{args.model}"

    out = args.out or f"results/claude_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
    records = read_log(out)
    # done = scored, no infra error and the same turn limit (as run_experiments.py --out)
    done = {run_key(r) for r in records if not r.get("infra_error") and r.get("exact") is not None
            and r.get("claude_max_turns") == args.max_steps}
    if done:
        print(f"{len(done)} runs already in {out}; skipping them")
    raw_dir = Path(out).with_name(Path(out).stem + "_raw")  # raw output of every run, MCP configs
    raw_dir.mkdir(exist_ok=True)
    mcp_configs = {False: raw_dir / "mcp_config.json", True: raw_dir / "mcp_config_cygnet.json"}
    for cygnet, path in mcp_configs.items():
        write_mcp_config(path, cygnet)

    stop, infra_in_a_row = False, 0
    with open(out, "a", encoding="utf-8") as f:
        for condition_name in condition_names:
            condition = CONDITIONS[condition_name]
            for q in questions:
                for rep in range(args.reps):
                    rec = {"condition": condition_name, "model": model,
                           "model_id": args.model, "qid": q["id"],
                           "level": q["level"], "rep": rep,
                           "time": datetime.now().isoformat()}
                    if condition["t2css"]:
                        rec["t2css_variant"] = args.t2css_variant
                        rec["t2css_k"] = t2css_k
                    if run_key(rec) in done:
                        continue
                    raw_path = raw_dir / f"{condition_name}_{q['id']}_r{rep}_{datetime.now():%H%M%S}.jsonl"
                    rec["claude_raw"] = str(raw_path)
                    rec["claude_max_turns"] = args.max_steps
                    system_prompt = t2css_prompts[q["id"]] if condition["t2css"] else SYSTEM_PROMPT
                    cmd = claude_command(q["question"], system_prompt, mcp_configs[condition["cygnet"]],
                                         args.model, args.max_steps)
                    try:
                        code, stderr, seconds = run_claude(cmd, raw_path)
                        fields = record_from_stream(raw_path.read_text(encoding="utf-8"), q)
                        # a stop at --max-turns is a model result, whatever the exit code
                        if code != 0 and fields["stop_reason"] != "max_model_turns":
                            raise RuntimeError(f"claude exited with code {code}: {stderr[-500:]}")
                        # same rule as run_experiments.py --out: the database was down, not the model wrong
                        if "Neo4j server unreachable" in json.dumps(fields["steps"], default=str):
                            raise ConnectionError("Hetionet was unreachable during this run")
                        rec.update(fields)
                        rec["latency_s"] = seconds
                        infra_in_a_row = 0
                        print(f"{condition_name:<16} {model:<20} {q['id']} r{rep} "
                              f"exact={rec['exact']!s:<5} steps={rec['n_steps']} "
                              f"turns={rec['model_turns']} tokens={rec['tokens']} {seconds:.0f}s")
                    except Exception as e:  # infrastructure failures are not counted as model mistakes
                        rec["infra_error"] = f"{type(e).__name__}: {e}"[:1000]
                        print(f"{condition_name:<16} {model:<20} {q['id']} r{rep} "
                              f"INFRA ERROR: {rec['infra_error'][:150]}")
                        infra_in_a_row += 1
                        if isinstance(e, StopAll) or infra_in_a_row >= MAX_INFRA_IN_A_ROW:
                            why = ("later runs would fail the same way" if isinstance(e, StopAll)
                                   else f"{infra_in_a_row} infrastructure errors in a row")
                            print(f"Stopping: {why}. Partial results are saved; once the cause is fixed,")
                            print(f"continue with the same command and --out {out}")
                            stop = True
                    f.write(json.dumps(rec, default=str, ensure_ascii=False) + "\n")
                    f.flush()
                    records.append(rec)
                    if stop:
                        break
                if stop:
                    break
            if stop:
                break
    print(f"\nLog: {out}")
    summarize(records)


if __name__ == "__main__":
    main()
