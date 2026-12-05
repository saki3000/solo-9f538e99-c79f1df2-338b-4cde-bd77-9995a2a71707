"""Flask 静态磨损均衡演练：HTTP 接口与页面入口。"""

from __future__ import annotations

from typing import Any

from flask import Flask, jsonify, render_template, request

from wearlevel import BLOCK_SIZE, WearLevelEngine

app = Flask(__name__)
engine = WearLevelEngine()


def _json_error(message: str, status: int = 400):
    return jsonify({"ok": False, "error": message}), status


def _as_int(value: Any, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"字段 {field} 必须是整数。")


@app.get("/")
def index():
    return render_template("index.html", block_size=BLOCK_SIZE)


@app.get("/api/state")
def api_state():
    return jsonify(engine.snapshot())


@app.get("/api/read")
def api_read():
    try:
        lpn = _as_int(request.args.get("lpn"), "lpn")
    except ValueError as exc:
        return _json_error(str(exc))
    page = engine.read(lpn)
    if not page:
        return jsonify({"found": False, "lpn": lpn}), 404
    return jsonify(page)


def _parse_writes():
    """校验并归一化批量写入的 JSON。

    支持两种写法：``{"writes": [...]}`` 或直接传数组；每条含 lpn、content、cold。
    """
    payload = request.get_json(silent=True)
    if isinstance(payload, dict):
        raw = payload.get("writes")
        keep_partial = bool(payload.get("keep_partial", False))
    elif isinstance(payload, list):
        raw = payload
        keep_partial = False
    else:
        raise ValueError("请提交 JSON 数组，或 {writes: [...], keep_partial: bool}。")
    if not isinstance(raw, list):
        raise ValueError("writes 必须是数组。")
    if not raw:
        raise ValueError("写入记录不能为空。")
    entries = []
    for idx, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"第 {idx} 条记录必须是对象。")
        try:
            lpn = _as_int(entry.get("lpn"), "lpn")
        except ValueError as exc:
            raise ValueError(f"第 {idx} 条记录：{exc}")
        if lpn < 0:
            raise ValueError(f"第 {idx} 条记录：逻辑页号不能为负数。")
        content = str(entry.get("content", "")).strip()
        if not content:
            raise ValueError(f"第 {idx} 条记录：内容不能为空。")
        if len(content) > 120:
            raise ValueError(f"第 {idx} 条记录：内容过长（最多 120 个字符）。")
        entries.append({"lpn": lpn, "content": content, "cold": bool(entry.get("cold", False))})
    return entries, keep_partial


@app.post("/api/write")
def api_write():
    payload = request.get_json(silent=True) or {}
    try:
        lpn = _as_int(payload.get("lpn"), "lpn")
    except ValueError as exc:
        return _json_error(str(exc))
    if lpn < 0:
        return _json_error("逻辑页号不能为负数。")
    content = str(payload.get("content", ""))
    cold = bool(payload.get("cold", False))
    result = engine.write(lpn, content, cold)
    if not result.get("ok"):
        return _json_error(result["error"])
    return jsonify(result)


@app.post("/api/write-batch")
def api_write_batch():
    try:
        entries, keep_partial = _parse_writes()
    except ValueError as exc:
        return _json_error(str(exc))
    result = engine.write_batch(entries, keep_partial)
    # 全部落盘 200；部分落盘/整批撤回 409，便于脚本识别未完整提交的批次。
    status = 200 if result["status"] == "success" else 409
    return jsonify(result), status
@app.post("/api/migrate")
def api_migrate():
    payload = request.get_json(silent=True) or {}
    try:
        threshold = _as_int(payload.get("threshold"), "threshold")
    except ValueError as exc:
        return _json_error(str(exc))
    if not 0 <= threshold <= 255:
        return _json_error("最小擦除次数差应在 0–255 之间。")
    result = engine.migrate(threshold)
    status = 200 if result["ok"] else 409
    return jsonify(result), status


@app.post("/api/fault")
def api_fault():
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled", False))
    try:
        at_page = _as_int(payload.get("at_page", 2), "at_page")
    except ValueError as exc:
        return _json_error(str(exc))
    result = engine.set_fault(enabled, at_page)
    if not result.get("ok"):
        return _json_error(result["error"])
    return jsonify(result)


@app.post("/api/reset")
def api_reset():
    engine.reset()
    return jsonify({"ok": True})


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
