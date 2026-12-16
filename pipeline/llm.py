"""LLM 客户端抽象：可插拔 provider，支持离线 mock。

真实调用走 OpenAI 兼容 HTTP 接口，仅用标准库 urllib（无三方依赖）。
无网络 / 联调产线控制流时用 MockLLMClient。
"""
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


def _ssl_context(verify=True):
    """构造 SSL 上下文。python.org 版 Python 默认找不到系统 CA，故优先用 certifi 的证书包；
    内网自签网关可把 verify 关掉。"""
    if not verify:
        return ssl._create_unverified_context()
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


@dataclass
class LLMResult:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""
    finish_reason: str = ""
    reasoning_tokens: int = 0
    # 测量故障留证用的原始材料（只有真实网关客户端填）：请求参数、网关原样 usage、响应头、
    # 流式统计（各类 delta 计数、reasoning/tool_calls 原文、耗时）。下游只在出故障时落盘。
    raw: dict = field(default=None, repr=False)


class LLMClient:
    def chat(self, messages, **kw) -> "LLMResult":
        raise NotImplementedError


class MockLLMClient(LLMClient):
    """离线桩：不产生真实内容，仅回可解析的占位 JSON，用于跑通控制流与成本统计。

    可注入 scripted={关键字: 文本} 让特定节点返回预设内容（便于本地演示/测试）。
    """
    def __init__(self, model="mock", scripted=None):
        self.model = model
        self.scripted = scripted or {}

    def chat(self, messages, **kw):
        last = messages[-1]["content"] if messages else ""
        for key, val in self.scripted.items():
            if key in last:
                return LLMResult(text=val, prompt_tokens=len(last) // 4,
                                 completion_tokens=len(val) // 4, model=self.model)
        text = json.dumps({"mock": True, "note": "无真实LLM，占位输出"}, ensure_ascii=False)
        return LLMResult(text=text, prompt_tokens=len(last) // 4,
                         completion_tokens=8, model=self.model)


class GatewayMeasurementFault(RuntimeError):
    """The configured route did not produce a verifiable complete response."""


class PilotBudgetExceeded(GatewayMeasurementFault):
    """A reported count exceeded the request cap. This response cannot be scored."""
    def __init__(self, limit, used, prompt):
        super().__init__("reported completion_tokens %d exceeded requested limit %d" % (used, limit))
        self.limit = limit
        self.used = used
        self.prompt = prompt if type(prompt) is int and prompt >= 0 else None


class PilotFrameLimit(GatewayMeasurementFault):
    """Stop consuming a stream. Frames cannot be converted to a token count."""
    def __init__(self, limit):
        super().__init__("pilot stream exceeded %d data frames" % limit)
        self.limit = limit


def pilot_frame_limit():
    limit = int(os.getenv("ALE_PILOT_MAX_FRAMES", "0"))
    if limit < 0:
        raise ValueError("ALE_PILOT_MAX_FRAMES must be nonnegative")
    return limit


def pilot_stream_seconds():
    """Optional limit on elapsed time at stream line boundaries, separate from socket idle time."""
    seconds = int(os.getenv("ALE_PILOT_STREAM_SECONDS", "0"))
    if seconds < 0:
        raise ValueError("ALE_PILOT_STREAM_SECONDS must be nonnegative")
    return seconds


def _validate_completion_usage(data, limit):
    if not limit:
        return
    usage = data.get("usage")
    if usage is None:
        return  # missing telemetry cannot establish a token count
    if not isinstance(usage, dict):
        raise GatewayMeasurementFault("invalid gateway usage")
    if "completion_tokens" in usage:
        used = usage["completion_tokens"]
        if type(used) is not int or used < 0:
            raise GatewayMeasurementFault("invalid completion_tokens")
        if used > limit:
            raise PilotBudgetExceeded(limit, used, usage.get("prompt_tokens"))


class OpenAICompatClient(LLMClient):
    def __init__(self, cfg):
        self.cfg = cfg
        # 优先用页面/配置里填入的 key，其次回退到环境变量
        self.api_key = getattr(cfg, "api_key", "") or os.environ.get(cfg.api_key_env, "")
        # 默认请求不变；只在网关明确拒绝 max_tokens 时切到新版参数，后续步骤复用。
        self._token_limit_field = "max_tokens"
        # A strict pilot binds one HTTP attempt to one receipt. Never negotiate by resending.
        self.strict_limit_field = None
        self.expected_response = None
        self.response_model = None

    def chat(self, messages, **kw):
        payload = {
            "model": self.cfg.model, "messages": messages,
            "temperature": kw.get("temperature", self.cfg.temperature),
        }
        # 不显式给 max_tokens 时，部分 OpenAI 兼容网关的默认上限很低（常见 4096/8000），
        # 推理型模型会把预算全烧在 reasoning 上、content 返空 → 盲解写出 0 文件、被静默记 0 分。
        # 故显式给足；默认 16000。注意：预算给太大时某些网关会因生成时间过长而 504。
        max_tokens = int(os.environ.get("ALE_LLM_MAX_TOKENS", "16000"))
        if max_tokens > 0:
            payload[self.strict_limit_field or self._token_limit_field] = max_tokens
        # 不少「始终思考」型模型不支持关闭思考，但认 reasoning_effort（flat 字段，如 low/high/max）。
        # 不降档则推理占满 token 预算 → content 返空；设 low 可让它尽快收束、把答案写进 content。
        effort = os.environ.get("ALE_LLM_REASONING_EFFORT", "").strip()
        if effort:
            payload["reasoning_effort"] = effort
        # 流式（默认开）：网关对非流式请求约 5 分钟无响应就 504，长输出（casegen 写代码 32000 token、
        # 推理档 agent 单步）稳定撞上；流式边生成边回包，连接不空闲就不超时（10-19 实测：
        # 非流式 Sonnet 5.5 写代码 3 次全 504，流式 5000 token 64s 正常收完）。ALE_LLM_STREAM=0 关掉。
        stream = os.environ.get("ALE_LLM_STREAM", "1") != "0"
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        if self.expected_response:
            self.response_model = None
        stream_seconds = pilot_stream_seconds() if self.expected_response and stream else 0
        frame_limit = pilot_frame_limit() if self.expected_response and stream else 0
        token_cap = max_tokens if self.expected_response and max_tokens > 0 else 0
        ctx = _ssl_context(getattr(self.cfg, "verify_ssl", True))
        # 网关偶发 connection reset / 超时，自动重试几次（指数退避）。
        # 超时给到 900s：盲解一条真实任务的输出动辄两万多 completion token，
        # 原来写死的 180s 会在推理型模型上稳定超时（实测 N7 造价那条撞到过）。
        attempts = 1 if self.strict_limit_field else int(os.environ.get("ALE_LLM_RETRIES", "3"))
        timeout = int(os.environ.get("ALE_LLM_TIMEOUT", "900"))
        last = None
        i = 0
        while i < attempts:
            req = urllib.request.Request(
                self.cfg.api_base.rstrip("/") + "/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + self.api_key})
            try:
                t0 = time.time()
                deadline = time.monotonic() + stream_seconds if stream_seconds else None
                with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                    headers = _keep_headers(r.headers)
                    data = (_read_stream(r, self.expected_response, deadline=deadline,
                                         token_cap=token_cap, frame_limit=frame_limit)
                            if stream else json.loads(r.read()))
                # 网关偶发回 200 但 choices 为 null（错误信封，如上游超时）：旧调用当瞬时故障重试。
                if not (isinstance(data, dict) and data.get("choices")):
                    error = "网关返回无 choices：%s" % json.dumps(data, ensure_ascii=False)[:300]
                    if self.expected_response:
                        raise GatewayMeasurementFault(error)
                    raise ConnectionError(error)
                choice = data["choices"][0]
                if self.expected_response:
                    actual = data.get("model")
                    if actual != self.expected_response:
                        raise GatewayMeasurementFault("responseModel mismatch: expected %r, got %r" %
                                                      (self.expected_response, actual))
                    if data.get("error") or choice.get("finish_reason") not in ("stop", "length"):
                        raise GatewayMeasurementFault("网关响应包含错误或异常 finish_reason=%r" %
                                                      choice.get("finish_reason"))
                    _validate_completion_usage(data, token_cap)
                    self.response_model = actual
                usage = data.get("usage") or {}
                detail = usage.get("completion_tokens_details") or {}
                return LLMResult(
                    text=choice["message"].get("content") or "",
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0),
                    model=data.get("model", self.cfg.model),
                    finish_reason=choice.get("finish_reason", ""),
                    reasoning_tokens=detail.get("reasoning_tokens", 0),
                    raw={"request": {**{k: payload.get(k) for k in
                                      ("model", "max_tokens", "reasoning_effort", "temperature", "stream")},
                                     **({"max_completion_tokens": payload["max_completion_tokens"]}
                                        if "max_completion_tokens" in payload else {})},
                         "attempt": i + 1, "elapsed_s": round(time.time() - t0, 2),
                         "usage": usage, "finish_reason": choice.get("finish_reason"),
                         "headers": headers, "stream": data.get("_stream")})
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, ValueError) as e:
                last = e
                if self.strict_limit_field:
                    raise GatewayMeasurementFault("strict pilot request failed. Check the receipt and limit field before any further request") from e
                if "max_tokens" in payload and _requires_completion_tokens(e):
                    # 参数协商不是测量故障重试，不消耗 retries；预算数值、effort、考法均不变。
                    # 一次 chat 最多切换一次，不因其他 400 猜参数或偷偷关思考。
                    payload["max_completion_tokens"] = payload.pop("max_tokens")
                    self._token_limit_field = "max_completion_tokens"
                    continue
                if i < attempts - 1:
                    wait = 1.5 * (i + 1)
                    # 429 限流：短退避没用，认 Retry-After 头，否则指数退避（封顶 60s）
                    if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                        ra = e.headers.get("Retry-After") if e.headers else None
                        wait = float(ra) if (ra and ra.isdigit()) else min(60.0, 8.0 * (2 ** i))
                    time.sleep(wait)
                i += 1
        raise RuntimeError("网关请求失败（重试 %d 次仍失败）：%s" % (attempts, last))


def _requires_completion_tokens(error):
    """只接受网关明确指示的 max_tokens → max_completion_tokens 协商。"""
    if not isinstance(error, urllib.error.HTTPError) or error.code != 400:
        return False
    try:
        detail = json.loads(error.read()).get("error") or {}
        message = str(detail.get("message", "")).lower()
        return (detail.get("param") == "max_tokens"
                and "max_completion_tokens" in message
                and ("not supported" in message or "unsupported" in message))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


_DROP_HEADERS = ("set-cookie", "authorization", "cookie")


def _keep_headers(h):
    """响应头原样留下（渠道/请求号/限流/上游状态都在这里），只去掉 cookie 类。"""
    try:
        return {k: v for k, v in h.items() if k.lower() not in _DROP_HEADERS}
    except Exception:  # noqa: BLE001 留证不许反过来打断测量
        return {}


def _read_stream(resp, expected_response=None, *, deadline=None, token_cap=0, frame_limit=0):
    """把 SSE 流（data: {...} 行）拼回非流式响应的形状，下游解析不用改。

    另在 `_stream` 里留统计：各类 delta 键出现次数、reasoning_content / tool_calls 原文、
    没有 finish_reason 的流（疑似中途断开）也看得出来。只用于故障留证，不改返回的 content。
    """
    text, fin, usage, model, n = [], "", {}, "", 0
    keys, reasoning, tool_calls, saw_done = {}, [], [], False
    # 工具标记失控早停（ALE_LLM_ABORT_MARKUP=N，默认 0 不启用）：Sonnet 5.5 在这个网关上偶发把自家
    # <invoke> 标记成千遍地写到 max_tokens（11-25 实测单步 130 s、1.4 万 token，网关不认 stop）。
    # 累计到 N 处就断流，finish_reason 记 length（与写满同一种故障），_stream.aborted_markup 留证。
    abort_at = int(os.environ.get("ALE_LLM_ABORT_MARKUP", "0") or 0)
    n_markup, aborted, carry = 0, False, ""
    for raw in resp:
        # A keep-alive comment resets the socket idle clock but not this deadline.
        if deadline is not None and time.monotonic() >= deadline:
            raise GatewayMeasurementFault("pilot stream time limit reached before completion")
        line = raw.decode("utf-8", "ignore").strip()
        if not line.startswith("data:"):
            continue
        d = line[5:].strip()
        if d == "[DONE]":
            saw_done = True
            break
        # Count data frames, including usage-only frames. [DONE] is a terminator.
        if frame_limit and n >= frame_limit:
            raise PilotFrameLimit(frame_limit)
        j = json.loads(d)
        _validate_completion_usage(j, token_cap)
        if j.get("error"):
            error = "网关流内报错：%s" % json.dumps(j["error"], ensure_ascii=False)[:300]
            if expected_response:
                raise GatewayMeasurementFault(error)
            raise ConnectionError(error)
        n += 1
        actual = j.get("model")
        if expected_response and actual and actual != expected_response:
            raise GatewayMeasurementFault("responseModel mismatch: expected %r, got %r" %
                                          (expected_response, actual))
        model = actual or model
        if j.get("usage"):
            usage = j["usage"]
        piece = []
        for c in j.get("choices") or []:
            delta = c.get("delta") or {}
            text.append(delta.get("content") or "")
            piece.append(delta.get("content") or "")
            for k, v in delta.items():
                if v not in (None, "", [], {}):
                    keys[k] = keys.get(k, 0) + 1
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
            if delta.get("tool_calls"):
                tool_calls.append(delta["tool_calls"])
            fin = c.get("finish_reason") or fin
        if abort_at and piece:
            # 增量计数：带上一段末尾 6 字符（不足一个完整 "<invoke"），跨 chunk 切开的标记也数得到
            s = carry + "".join(piece)
            n_markup += s.count("<invoke")
            carry = s[-6:]
            if n_markup >= abort_at:
                aborted, fin = True, "length"
                break
    if expected_response and not aborted and not (saw_done and fin):
        raise GatewayMeasurementFault("网关流未完整结束（[DONE]=%s，finish_reason=%r）" % (saw_done, fin))
    if not n:
        raise ConnectionError("网关流式响应为空")
    return {"model": model, "usage": usage,
            "choices": [{"message": {"content": "".join(text)}, "finish_reason": fin}],
            "_stream": {"chunks": n, "saw_done": saw_done, "delta_keys": keys,
                        "reasoning_content": "".join(reasoning), "tool_calls": tool_calls,
                        **({"aborted_markup": n_markup} if aborted else {})}}


def get_client(cfg):
    if cfg.provider == "openai":
        return OpenAICompatClient(cfg)
    return MockLLMClient(cfg.model)
