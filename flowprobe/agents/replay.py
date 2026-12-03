"""Fingerprint replay — deterministic step execution without LLM calls.

FingerprintReplayer.try_replay() attempts to execute a recorded fingerprint
against the live browser. Returns StepStatus on success, None on failure
(caller should fall back to the full ReAct loop).

Execution tiers (called from react_agent.py):
  Tier 1 — try_replay()  — stored selectors, zero LLM calls
  Tier 2 — full ReAct loop (in react_agent.py)
"""
from __future__ import annotations

import re
from typing import Any

from flowprobe.agents.console import console, ts
from flowprobe.agents.session_utils import resolve_template, snap_from_messages
from flowprobe.fingerprint import SelectorRecord, StepFingerprint
from flowprobe.loader import Step, StepStatus
from flowprobe.logger import get_logger

log = get_logger(__name__)


def replay_selector(
    tool: str,
    selectors: list[SelectorRecord],
    args: dict[str, Any],
    session: Any,       # BrowserAdapter
) -> str:
    """Try stored selectors in order for click/hover/fill_field. Returns result string.

    If args contains element_type (button|link|option|tab), a role-based Playwright
    locator is tried first — before stored XPaths — because it uses the LLM's
    aria-derived knowledge and is immune to DOM position changes.
    """
    page = session._page
    desc = args.get("element_description", "").rstrip(" *").strip()
    element_type = args.get("element_type", "")

    # Role-based locator from element_type — tried before stored selectors
    if tool == "click" and element_type and desc:
        _role_map = {"button": "button", "link": "link", "option": "option", "tab": "tab"}
        role = _role_map.get(element_type)
        if role:
            try:
                loc = page.get_by_role(role, name=desc).first
                if loc.count() > 0:
                    loc.click(timeout=5000)
                    page.wait_for_timeout(400)
                    return f"clicked (replay:role:{role})"
            except Exception:
                pass  # fall through to stored selectors

    for sel in selectors:
        try:
            if sel.type in ("xpath", "xpath_structural"):
                loc = page.locator(f"xpath={sel.value}").first
            elif sel.type == "aria_label":
                loc = page.locator(f'[aria-label="{sel.value}"]').first
            elif sel.type == "text":
                loc = page.get_by_text(sel.value, exact=True).first
            else:
                continue

            if tool == "click":
                loc.click(timeout=5000)
                page.wait_for_timeout(400)
                sel.successes += 1
                return f"clicked (replay:{sel.type})"
            elif tool == "hover":
                loc.hover(timeout=5000)
                page.wait_for_timeout(600)
                sel.successes += 1
                return f"hovered (replay:{sel.type})"
            elif tool == "fill_field":
                value = args.get("value", "")
                if sel.type in ("xpath", "xpath_structural"):
                    success = session.fill_by_xpath(sel.value, value)
                    if not success:
                        sel.failures += 1
                        continue
                else:
                    loc.fill(value, timeout=5000)
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(300)
                sel.successes += 1
                return f"filled (replay:{sel.type})"
        except Exception:
            sel.failures += 1
            continue

    # JS click fallback — some buttons respond to el.click() but not Playwright's
    # actionability-checked click (e.g. Ivalua's Save button).
    if tool == "click":
        for sel in selectors:
            if sel.type in ("xpath", "xpath_structural"):
                try:
                    xpath_js = sel.value.replace("\\", "\\\\").replace('"', '\\"')
                    clicked = page.evaluate(f"""() => {{
                        const r = document.evaluate(
                            "{xpath_js}", document, null,
                            XPathResult.FIRST_ORDERED_NODE_TYPE, null
                        );
                        const el = r.singleNodeValue;
                        if (el) {{ el.click(); return true; }}
                        return false;
                    }}""")
                    if clicked:
                        sel.successes += 1
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=5000)
                        except Exception:
                            page.wait_for_timeout(800)
                        return "clicked (replay:xpath-js)"
                except Exception:
                    pass

    return "error: all selectors failed"


def _page_text(session: Any) -> str | None:
    """Visible text of the page and all its frames, or None if it can't be read.

    Used to tell whether a replayed select actually changed the page (a filter chip
    appearing, a value showing) independent of the aria snapshot's focused view.
    """
    try:
        parts = []
        for frame in session._page.frames:
            try:
                parts.append(frame.inner_text("body"))
            except Exception:
                continue
        return "\n".join(parts)
    except Exception:
        return None


def _select_took_effect(session: Any, before: str | None, value: str, timeout_ms: int = 3000) -> bool:
    """True if the page changed after a replayed select AND now shows the chosen value.

    A select that reports success but changes nothing (e.g. the xpath hit a hidden or
    wrong control) must not let replay carry on: later steps and the verdict would then
    run against a page missing that filter. If the page text can't be read, don't block.
    """
    if before is None or not value:
        return True
    waited = 0
    while True:
        after = _page_text(session)
        if after is None:
            return True
        if after != before and value.lower() in after.lower():
            return True
        if waited >= timeout_ms:
            return False
        session._page.wait_for_timeout(300)
        waited += 300


_VERDICT_CHECK_PROMPT = (
    "You are checking one step of an automated web test.\n"
    "Step: {description}\n"
    "Expected outcome: {expected}\n\n"
    "Below is the current page (accessibility snapshot). Decide whether the page shows the "
    "expected outcome. Look at the actual content, not only labels or filter text: for example, "
    "if a list is expected it must contain rows, and if rows should match filters they must.\n"
    "Answer on the first line with PASS or FAIL, then one short sentence why.\n\n"
    "{snapshot}"
)


def _llm_confirms(llm: Any, step: Step, snapshot: str) -> tuple[bool, str]:
    """Ask the fast model whether the page shows the step's expected outcome.

    Fails open: if there is no client or the call errors (rate limit, content filter),
    replay keeps its string-assertion result rather than forcing a full ReAct run.
    """
    if llm is None:
        return True, ""
    prompt = _VERDICT_CHECK_PROMPT.format(
        description=step.description, expected=step.expected, snapshot=snapshot[:12000]
    )
    try:
        answer = llm.extract(prompt, {"step_id": step.id, "purpose": "replay_verdict_check"}).strip()
    except Exception as exc:
        log.warning("replay verdict check skipped — %s", exc, extra={"event": "replay_verdict_check_error", "step_id": step.id})
        return True, ""
    return answer.upper().startswith("PASS"), answer


class FingerprintReplayer:
    """Replays a stored fingerprint deterministically — no LLM involved."""

    def try_replay(
        self,
        step: Step,
        session: Any,               # BrowserAdapter
        evidence: Any,              # EvidenceStore
        fp: StepFingerprint,
        snap: dict[str, str],
        session_data: dict[str, str] | None = None,
        skip_navigate: bool = False,
        llm: Any = None,            # LLMClient — used for the fast-model verdict check
    ) -> StepStatus | None:
        """
        Attempt to replay a fingerprint.
        Returns StepStatus on success, None if any action fails (triggers ReAct fallback).
        """
        sd = session_data or {}
        last_snapshot = ""
        prev_tool = ""

        log.debug("replay starting", extra={
            "event": "replay_start",
            "step_id": step.id,
            "action_count": len(fp.actions),
            "url": session.current_url(),
        })

        for action in fp.actions:
            tool = action.tool
            args = action.args

            if tool == "navigate":
                target = resolve_template(args["target"], sd)
                if skip_navigate:
                    print(f"           [replay] navigate({target!r}) skipped — navigation_mode=continue")
                    log.debug("replay navigate skipped", extra={"event": "replay_action", "step_id": step.id, "tool": "navigate", "target": target, "skipped": True})
                    continue
                url_before = session.current_url()
                result = session.navigate(target)
                url_after = session.current_url()
                evidence.log_action(f"navigate({target}) [replay]", result)
                log.debug("replay action", extra={
                    "event": "replay_action",
                    "step_id": step.id,
                    "tool": "navigate",
                    "target": target,
                    "result_summary": result[:200],
                    "success": not result.startswith("error"),
                    "url_before": url_before,
                    "url_after": url_after,
                    "navigated": url_before != url_after,
                })
                if result.startswith("error"):
                    if "ERR_ABORTED" not in result:
                        log.debug("replay failed — navigate error", extra={"event": "replay_fail", "step_id": step.id, "tool": "navigate", "result": result[:200]})
                        return None
                    print(f"           [replay] navigate ERR_ABORTED (redirect) — continuing")

            elif tool == "read_page":
                pass  # skip observational reads during replay

            elif tool == "select_filter":
                filter_label = args.get("filter_label", "")
                raw_value = args.get("option_value", "")
                option_value = re.sub(
                    r"\{\{(\w+)\}\}",
                    lambda m: step.data.get(m.group(1), sd.get(m.group(1), m.group(0))),
                    raw_value,
                )
                container_attr = args.get("container_attribute") or args.get("scoped_selector", "")
                text_before = _page_text(session)
                result = session.select_filter(filter_label, option_value, container_attr)
                evidence.log_action(f"select_filter({filter_label!r}, {option_value!r}) [replay]", result)
                if result.startswith("error"):
                    log.debug("replay failed — select_filter error", extra={"event": "replay_fail", "step_id": step.id, "tool": "select_filter", "result": result[:200]})
                    return None
                if not _select_took_effect(session, text_before, option_value):
                    log.debug("replay failed — select_filter had no effect", extra={"event": "replay_fail", "step_id": step.id, "tool": "select_filter", "filter": filter_label})
                    return None
                session._last_interacted_label = filter_label.rstrip(" *").strip()

            elif tool == "select_option":
                field_label = args.get("field_label", "")
                raw_value = args.get("option_value", "")
                option_value = re.sub(
                    r"\{\{(\w+)\}\}",
                    lambda m: step.data.get(m.group(1), sd.get(m.group(1), m.group(0))),
                    raw_value,
                )
                text_before = _page_text(session)
                xpath_sels = [s for s in action.selectors if s.type in ("xpath", "xpath_structural")]
                if xpath_sels:
                    sel = xpath_sels[0]
                    success = session.fill_by_xpath(sel.value, option_value)
                    if success:
                        sel.successes += 1
                        result = "filled via xpath (replay:select_option)"
                    else:
                        sel.failures += 1
                        result = session.select_option(field_label, option_value)
                else:
                    result = session.select_option(field_label, option_value)
                evidence.log_action(f"select_option({field_label!r}, {option_value!r}) [replay]", result)
                if result.startswith("error"):
                    return None
                if not _select_took_effect(session, text_before, option_value):
                    log.debug("replay failed — select_option had no effect", extra={"event": "replay_fail", "step_id": step.id, "tool": "select_option", "field": field_label})
                    return None
                session._last_interacted_label = field_label.rstrip(" *").strip()

            elif tool == "download_file":
                # Replay a download — must wrap the click in expect_download so
                # Playwright intercepts the file instead of discarding it (headless).
                desc = args.get("element_description", "")
                url_before = session.current_url()
                if action.selectors:
                    try:
                        with session._page.expect_download(timeout=30000) as dl_info:
                            result = replay_selector("click", action.selectors, args, session)
                        if not result.startswith("error"):
                            download = dl_info.value
                            from pathlib import Path as _Path
                            if session.run_id:
                                dest_dir = _Path("evidence") / session.run_id / "downloads"
                                dest_dir.mkdir(parents=True, exist_ok=True)
                            else:
                                import tempfile
                                dest_dir = _Path(tempfile.mkdtemp())
                            dest = dest_dir / (download.suggested_filename or "download")
                            download.save_as(str(dest))
                            token = f"downloaded_file_{len(session._downloads) + 1}"
                            session._downloads[token] = dest
                            result = (
                                f"downloaded '{download.suggested_filename}' "
                                f"({dest.stat().st_size} bytes) → token: {token} [replay]"
                            )
                            if evidence.produces_type and download.suggested_filename:
                                evidence.set_artifact(filename=download.suggested_filename, url="")
                    except Exception as e:
                        result = f"error: download failed for '{desc}': {e}"
                else:
                    result = session.download_file(desc)
                url_after = session.current_url()
                evidence.log_action(f"download_file(...) [replay]", result)
                log.debug("replay action", extra={
                    "event": "replay_action",
                    "step_id": step.id,
                    "tool": "download_file",
                    "description": desc,
                    "result_summary": result[:200],
                    "success": not result.startswith("error"),
                    "url_before": url_before,
                    "url_after": url_after,
                    "navigated": url_before != url_after,
                })
                if result.startswith("error"):
                    log.debug("replay failed — download error", extra={"event": "replay_fail", "step_id": step.id, "tool": "download_file", "result": result[:200]})
                    return None

            elif tool == "click_by_id":
                element_id = args.get("element_id", "")
                url_before = session.current_url()
                try:
                    session._page.locator(f"#{element_id}").first.click(timeout=5000)
                    result = f"clicked by id={element_id!r} [replay]"
                except Exception:
                    try:
                        clicked = session._page.evaluate(f"""() => {{
                            const el = document.getElementById("{element_id}");
                            if (el) {{ el.click(); return true; }}
                            return false;
                        }}""")
                        result = f"clicked by id={element_id!r} [replay:js]" if clicked else f"error: id={element_id!r} not found"
                    except Exception as exc:
                        result = f"error: click_by_id failed: {exc}"
                url_after = session.current_url()
                evidence.log_action(f"click_by_id(element_id={element_id!r}) [replay]", result)
                if result.startswith("error"):
                    return None

            elif tool in ("click", "hover", "fill_field"):
                if action.selectors:
                    resolved_args = dict(args)
                    if tool == "fill_field" and "value" in resolved_args:
                        resolved_args["value"] = re.sub(
                            r"\{\{(\w+)\}\}",
                            lambda m: step.data.get(m.group(1), m.group(0)),
                            resolved_args["value"],
                        )
                    url_before = session.current_url()
                    result = replay_selector(tool, action.selectors, resolved_args, session)
                    url_after = session.current_url()
                else:
                    log.debug("replay failed — no selectors", extra={"event": "replay_fail", "step_id": step.id, "tool": tool})
                    return None
                evidence.log_action(f"{tool}(...) [replay]", result)
                log.debug("replay action", extra={
                    "event": "replay_action",
                    "step_id": step.id,
                    "tool": tool,
                    "description": args.get("element_description", args.get("field_label", "")),
                    "result_summary": result[:200],
                    "success": not result.startswith("error"),
                    "url_before": url_before,
                    "url_after": url_after,
                    "navigated": url_before != url_after,
                })
                if result.startswith("error"):
                    log.debug("replay failed — selector error", extra={"event": "replay_fail", "step_id": step.id, "tool": tool, "result": result[:200]})
                    return None
                if tool == "fill_field":
                    session._last_interacted_label = args.get("field_label", "").rstrip(" *").strip()
                elif tool == "click":
                    if prev_tool != "fill_field":
                        session._last_interacted_label = ""

            elif tool == "take_screenshot":
                label = args.get("label", "replay")
                path = evidence.save_screenshot(session.page, f"{step.id}_{label}")
                evidence.log_action(f"take_screenshot(label={label!r}) [replay]", path)

            elif tool == "verify_claim":
                # Poll instead of a fixed wait: re-read the page until every assertion
                # holds (page finished loading) or the deadline passes. Nothing here
                # assumes what the page contains, so it works for steps with no table.
                try:
                    session._page.wait_for_load_state("networkidle", timeout=3000)
                except Exception:
                    pass
                deadline_ms, waited_ms = 10000, 0
                while True:
                    last_snapshot = session.read_page()
                    snapshot_lower = last_snapshot.lower()
                    if not action.assertions or all(a.lower() in snapshot_lower for a in action.assertions):
                        break
                    if waited_ms >= deadline_ms:
                        return None  # page content changed — fall back to ReAct
                    session.page.wait_for_timeout(1000)
                    waited_ms += 1000
                snap_from_messages(
                    [{"role": "tool", "content": last_snapshot}], snap
                )

                passed, answer = _llm_confirms(llm, step, last_snapshot)
                if not passed:
                    log.info("replay verdict check failed — falling back to ReAct", extra={"event": "replay_verdict_check_fail", "step_id": step.id, "answer": answer[:300]})
                    console.print(f"           [dim yellow]replay verdict check failed: {answer[:150]}[/dim yellow]")
                    return None

                verdict = args.get("verdict", "verified")
                confidence = args.get("confidence", "high")
                reasoning = args.get("reasoning", "replayed from fingerprint")
                xpath = session._highlight_last_element()
                evidence.save_screenshot(session.page, f"{step.id}_verdict_{verdict}")
                if xpath:
                    session._unhighlight_element(xpath)
                evidence.set_verdict(verdict, confidence, f"[replay] {reasoning}")
                step.status = StepStatus(verdict)
                log.debug("replay succeeded", extra={"event": "replay_success", "step_id": step.id, "verdict": verdict, "url": session.current_url()})
                return step.status

            prev_tool = tool

        log.debug("replay failed — no verify_claim reached", extra={"event": "replay_fail", "step_id": step.id, "reason": "no_verify_claim", "url": session.current_url()})
        return None  # no verify_claim found in fingerprint
