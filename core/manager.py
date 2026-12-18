"""
API_CORE: Robust OpenAI-Compatible API Client

This module defines the core client logic, standardized result structure (APIResult),
and the error classification system used across all synchronous and asynchronous API calls.
The client implements intelligent retries (exponential backoff) and session self-healing
for transient errors.
"""
import socket
import time
import logging
import datetime
import threading
import random
import json
import uuid
import asyncio
import inspect
from dataclasses import dataclass
from enum import Enum
from abc import ABC, abstractmethod
from typing import Optional, Dict, Any, Iterable, List

from AIClientCenter.core.result import APIResult
from AIClientCenter.core.state_logger import ClientStateSQLiteLogger
from AIClientCenter.core.budget import BudgetDecision, BudgetPolicy
from AIClientCenter.core.rate_limit import estimate_message_tokens, estimate_text_tokens

logger = logging.getLogger(__name__)

CLIENT_PRIORITY_MOST_PRECIOUS = 100  # Precious API resource has the lowest using priority.
CLIENT_PRIORITY_EXPENSIVE = 80
CLIENT_PRIORITY_NORMAL = 50
CLIENT_PRIORITY_CONSUMABLES = 20
CLIENT_PRIORITY_FREEBIE = 0  # Prioritize using the regularly reset free quota

CLIENT_PRIORITY_HIGHER = -5
CLIENT_PRIORITY_LOWER = 5

CLIENT_PRIORITY_MORE_PRECIOUS = CLIENT_PRIORITY_LOWER
CLIENT_PRIORITY_LESS_PRECIOUS = CLIENT_PRIORITY_HIGHER


def _json_bytes(value: Any) -> int:
    try:
        return len(json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), default=str,
        ).encode("utf-8"))
    except Exception:
        return len(str(value).encode("utf-8", errors="replace"))


def _optional_usage_int(usage: Dict[str, Any], *names: str) -> Optional[int]:
    for name in names:
        if name not in usage:
            continue
        try:
            return max(0, int(usage[name]))
        except (TypeError, ValueError):
            continue
    return None


def _response_observation(response: Any) -> Dict[str, Any]:
    if not isinstance(response, dict):
        return {
            "logical_output_bytes": _json_bytes(response),
            "estimated_output_tokens": estimate_text_tokens(response),
            "token_source": "estimated",
        }
    choices = response.get("choices") or []
    first_choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = first_choice.get("message") if isinstance(first_choice, dict) else {}
    content = message.get("content", "") if isinstance(message, dict) else ""
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    reported_input = _optional_usage_int(usage, "prompt_tokens", "input_tokens")
    reported_output = _optional_usage_int(usage, "completion_tokens", "output_tokens")
    reported_total = _optional_usage_int(usage, "total_tokens")
    prompt_details = (
        usage.get("prompt_tokens_details")
        if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    )
    completion_details = (
        usage.get("completion_tokens_details")
        if isinstance(usage.get("completion_tokens_details"), dict) else {}
    )
    cached_input = _optional_usage_int(
        usage, "prompt_cache_hit_tokens", "cached_input_tokens")
    if cached_input is None:
        cached_input = _optional_usage_int(prompt_details, "cached_tokens")
    uncached_input = _optional_usage_int(usage, "prompt_cache_miss_tokens")
    if uncached_input is None and reported_input is not None and cached_input is not None:
        uncached_input = max(0, reported_input - cached_input)
    reasoning_output = _optional_usage_int(
        completion_details, "reasoning_tokens")
    reported = any(
        value is not None
        for value in (reported_input, reported_output, reported_total)
    )
    return {
        "logical_output_bytes": _json_bytes(response),
        "estimated_output_tokens": estimate_text_tokens(content),
        "reported_input_tokens": reported_input,
        "reported_output_tokens": reported_output,
        "reported_total_tokens": reported_total,
        "cached_input_tokens": cached_input,
        "uncached_input_tokens": uncached_input,
        "reasoning_output_tokens": reasoning_output,
        "token_source": "reported" if reported else "estimated",
        "finish_reason": first_choice.get("finish_reason"),
    }


# 设置全局默认 Socket 超时
# 防止 DNS 解析或 SSL 握手无限期卡死（requests 的 timeout 有时管不到这里）
# 实践中来看，硅基流动的API频繁会触发这个timeout，设置短一些以提高效率。一般对话不会超过3分钟。
socket.setdefaulttimeout(300)


class ClientStatus(Enum):
    """Status of AI client"""
    UNKNOWN = "unknown"
    AVAILABLE = "available"
    ERROR = "error"
    UNAVAILABLE = "unavailable"

    @classmethod
    def _missing_(cls, value):
        return cls.ERROR


class CircuitState(Enum):
    """按需恢复状态；与对外 ClientStatus 分离，避免把冷却误报成永久下线。"""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"
    QUARANTINED = "quarantined"


@dataclass(frozen=True)
class HealthPolicy:
    """无定时探测的 Client 故障恢复策略。"""

    failure_threshold: int = 2
    initial_backoff_sec: float = 30.0
    max_backoff_sec: float = 1800.0
    jitter_ratio: float = 0.2

    def __post_init__(self):
        if self.failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if self.initial_backoff_sec <= 0:
            raise ValueError("initial_backoff_sec must be positive")
        if self.max_backoff_sec < self.initial_backoff_sec:
            raise ValueError("max_backoff_sec must be >= initial_backoff_sec")
        if not 0 <= self.jitter_ratio <= 1:
            raise ValueError("jitter_ratio must be between 0 and 1")


class ClientVisibility(Enum):
    PUBLIC = "public"          # 正常参与自动分配
    PRIVATE = "private"        # 默认不参与，除非调用者允许/指定
    NAME_ONLY = "name_only"    # 只允许按 target_client_name 精确获取


class BaseAIClient(ABC):
    """
    Base class for all AI clients.

    Capabilities:
    - Abstract interface for API calls.
    - Status management (Available/Busy/Error).
    - Unified error handling leveraging the structured APIResult from the underlying client.

    Usage Tracking & Quotas:
    - This base class does NOT track token usage or limits.
    - To enable these features, your client class must inherit from `ClientMetricsMixin`.

    Example:
        class OpenAIClient(ClientMetricsMixin, BaseAIClient):
            def __init__(self, ...):
                ClientMetricsMixin.__init__(self, quota_config=...)
                BaseAIClient.__init__(self, ...)
    """

    def __init__(self,
                 name: str,
                 api_token: str,
                 priority: int = CLIENT_PRIORITY_NORMAL,
                 group_id: str = "default",
                 visibility: ClientVisibility = ClientVisibility.PUBLIC,
                 budget_policy: Optional[BudgetPolicy] = None,
                 health_policy: Optional[HealthPolicy] = None,
                 observation_context: Optional[Dict[str, Any]] = None,
                 tags: Optional[Iterable[str]] = None):
        """
        Initialize AI client with token and priority.

        Args:
            name: The name of AI Client
            api_token: API token for authentication
            priority: Client priority (lower number = higher priority)
            tags: 能力/特性标签（如 low_sensitivity 表示低敏感审查、strong 表示强模型），
                供调度侧按标签过滤；默认空。
        """
        self.name = name
        self.api_token = api_token
        self.priority = priority
        self.group_id = group_id
        self.visibility = visibility
        self.tags = frozenset(str(t).strip() for t in (tags or ()) if str(t).strip())
        # 预算是调度附加信息，不是 Client 的可执行状态。默认未知额度且不阻断。
        self.budget_policy = budget_policy or BudgetPolicy()
        self.health_policy = health_policy or HealthPolicy()
        # 兼容旧配置字段；自动健康检查已改为完全按需，不再读取此值发起请求。
        self.active_health_checks = False

        self.event_sink: Optional[ClientStateSQLiteLogger] = None
        self._event_sinks = []
        self.observation_context = {
            str(key): value for key, value in (observation_context or {}).items()
            if value is not None
        }

        self._lock = threading.RLock()
        self._status = {
            'status': ClientStatus.UNKNOWN,
            'status_last_updated': 0.0,
            'last_acquired': 0.0,
            'last_released': 0.0,
            'last_chat': 0.0,
            'last_test': 0.0,
            'acquire_count': 0,
            'chat_count': 0,
            'error_count': 0,
            'error_sum': 0,
            'in_use': False,
            'acquired': False,
            'circuit_state': CircuitState.CLOSED,
            'retry_not_before': 0.0,
            'circuit_open_count': 0,
            'last_failure_reason': None,
            'recovery_trial_started': False,
            'quality_feedback_count': 0,
            'quality_failure_count': 0,
            'consecutive_quality_failures': 0,
            'quality_score': 100.0,
            'quality_feedback_at': None,
        }

        self.test_prompt = "If you are working, please respond with 'OK'."
        self.expected_response = "OK"

    # -------------------------------------- User interface --------------------------------------

    def chat(self,
             messages: List[Dict[str, str]],
             model: Optional[str] = None,
             temperature: float = 0.7,
             max_tokens: int = 4096,
             is_health_check: bool = False) -> Dict[str, Any]:
        """
        Executes a chat completion request.

        This method is the primary entry point for consumers and handles:
        1. Client status check (busy/unavailable).
        2. Locking/unlocking the client.
        3. Calling the subclass's API execution method (`_chat_completion_sync`).
        4. Translating the unified `APIResult` into a final status/response.
        """

        with self._lock:
            if self._status['status'] == ClientStatus.UNAVAILABLE and not is_health_check:
                return {'error': 'client_unavailable', 'message': 'Client is marked as unavailable.'}
            if self._status['in_use']:
                return {'error': 'client_busy', 'message': 'Client is busy (in use).'}
            if not is_health_check:
                circuit_state = self._status['circuit_state']
                if circuit_state == CircuitState.QUARANTINED:
                    return {
                        'error': 'client_quarantined',
                        'message': 'Client requires configuration change or manual recovery.'
                    }
                if circuit_state == CircuitState.OPEN:
                    retry_not_before = self._status['retry_not_before']
                    now = time.time()
                    if now < retry_not_before:
                        return {
                            'error': 'client_cooldown',
                            'retry_after': max(0.0, retry_not_before - now),
                            'message': 'Client is cooling down after repeated failures.'
                        }
                    self._set_circuit_state_locked(CircuitState.HALF_OPEN)
                    self._status['recovery_trial_started'] = True
                elif circuit_state == CircuitState.HALF_OPEN:
                    if self._status['recovery_trial_started']:
                        return {
                            'error': 'client_recovery_in_progress',
                            'message': 'Another real request is validating this client.'
                        }
                    self._status['recovery_trial_started'] = True
            self._status['in_use'] = True
            self._status['chat_count'] += 1

        start_ts = time.time()
        request_id = uuid.uuid4().hex
        chosen_model = model or (self.get_current_model() if hasattr(self, "get_current_model") else None)
        logical_input_bytes = _json_bytes({
            "model": chosen_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        })
        estimated_input_tokens = estimate_message_tokens(messages)
        response_data = None
        response_metrics = None

        self._emit_event({
            "type": "chat_start",
            "ts": start_ts,
            "request_id": request_id,
            "client_name": self.name,
            "model": chosen_model,
            "is_health_check": bool(is_health_check),
        })

        final_success = False
        final_error = None

        try:
            # Subclass implements this, returning the structured APIResult from API_CORE
            result: APIResult = self._chat_completion_sync(messages, model, temperature, max_tokens, is_health_check)

            # --- New Logic: Handle based on APIResult structure ---

            # 1. Successful response (API_CORE handled all retries/connections)
            if result.get('success', False):
                final_success = True
                # result['data'] is the LLM response JSON
                response_data = result['data']
                response_metrics = _response_observation(response_data)
                if isinstance(response_data, dict):
                    response_data.setdefault("_ai_client_meta", {})["request_id"] = request_id
                return self._handle_llm_response(response_data, messages)

            # 2. Failed response (error reported by API_CORE)
            error_data = result.get('error')

            final_success = False
            final_error = error_data

            if error_data:
                # Delegate to the unified error handler
                response_data = self._handle_unified_error(error_data)
                if isinstance(response_data, dict):
                    response_data.setdefault(
                        "_ai_client_meta", {})["request_id"] = request_id
                return response_data

            # 3. Unknown failure mode (should not happen if API_CORE is working)
            logger.error(f"Unknown APIResult structure: {result}")
            response_data = self._handle_exception(
                ValueError("API client returned an ambiguous result."))
            if isinstance(response_data, dict):
                response_data.setdefault(
                    "_ai_client_meta", {})["request_id"] = request_id
            return response_data

        except Exception as e:
            final_error = {"type": "EXCEPTION", "code": '', "message": str(e)}
            # Catches errors happening outside of the API call (e.g., locking issue, subclass error)
            response_data = self._handle_exception(e)
            if isinstance(response_data, dict):
                response_data.setdefault(
                    "_ai_client_meta", {})["request_id"] = request_id
            return response_data

        finally:
            with self._lock:
                self._status['in_use'] = False
                # 重要：无论成功或失败，只要尝试了 chat，都应该更新 last_chat
                self._status['last_chat'] = time.time()

            end_ts = time.time()
            if response_metrics is None:
                response_metrics = _response_observation(response_data)
            if response_data is None and final_error is not None:
                response_metrics["logical_output_bytes"] = _json_bytes(final_error)
            observed_model = (
                response_data.get("model")
                if isinstance(response_data, dict) and response_data.get("model")
                else model or (
                    self.get_current_model()
                    if hasattr(self, "get_current_model") else chosen_model
                )
            )

            self._emit_event({
                "type": "chat_end",
                "ts": end_ts,
                "started_at": start_ts,
                "elapsed_ms": (end_ts - start_ts) * 1000.0,
                "request_id": request_id,
                "client_name": self.name,
                "model": observed_model,
                "group_id": self.group_id,
                "is_health_check": bool(is_health_check),
                "success": bool(final_success),
                "error": final_error,  # may be None or dict
                "logical_input_bytes": logical_input_bytes,
                "estimated_input_tokens": estimated_input_tokens,
                **response_metrics,
                "_client_obj": self,
            })

    def get_status(self, key: Optional[str] = None) -> Any:
        with self._lock:
            return self._status.get(key, None) if key else self._status.copy()

    def record_quality_feedback(self, valid: bool) -> None:
        """记录业务结果质量，不把 schema 不合格误报成网络故障。"""
        with self._lock:
            self._status['quality_feedback_count'] += 1
            self._status['quality_feedback_at'] = time.monotonic()
            if valid:
                self._status['consecutive_quality_failures'] = 0
            else:
                self._status['quality_failure_count'] += 1
                self._status['consecutive_quality_failures'] += 1
            previous = float(self._status.get('quality_score', 100.0))
            target = 100.0 if valid else 0.0
            self._status['quality_score'] = round(previous * 0.8 + target * 0.2, 2)

    def _set_circuit_state_locked(self, state: CircuitState) -> None:
        old_state = self._status['circuit_state']
        self._status['circuit_state'] = state
        if state != CircuitState.HALF_OPEN:
            self._status['recovery_trial_started'] = False
        if old_state != state:
            self._emit_event({
                "type": "circuit_change",
                "ts": time.time(),
                "client_name": self.name,
                "old_state": old_state.value,
                "new_state": state.value,
                "retry_not_before": self._status['retry_not_before'],
                "_client_obj": self,
            })
            logger.info("Client %s circuit changed from %s to %s",
                        self.name, old_state.value, state.value)

    def _record_transient_failure(self, reason: str = "transient_error",
                                  retry_after_sec: Optional[float] = None) -> None:
        """记录可恢复故障；达到阈值后只在真实需求到来时半开试运行。"""
        self._increase_error_count()
        self._update_client_status(ClientStatus.ERROR)
        with self._lock:
            self._status['last_failure_reason'] = str(reason)
            error_count = self._status['error_count']
            if error_count < self.health_policy.failure_threshold:
                return
            exponent = max(0, error_count - self.health_policy.failure_threshold)
            delay = min(
                self.health_policy.max_backoff_sec,
                self.health_policy.initial_backoff_sec * (2 ** exponent),
            )
            if retry_after_sec is not None:
                try:
                    delay = max(delay, float(retry_after_sec))
                except (TypeError, ValueError):
                    pass
            jitter = delay * self.health_policy.jitter_ratio
            if jitter:
                delay = max(0.1, delay + random.uniform(-jitter, jitter))
            self._status['retry_not_before'] = time.time() + delay
            self._status['circuit_open_count'] += 1
            self._set_circuit_state_locked(CircuitState.OPEN)

    def _mark_permanent_failure(self, reason: str = "permanent_error") -> None:
        """永久错误进入隔离；不会被后台或时间流逝自动恢复。"""
        self._increase_error_count()
        with self._lock:
            self._status['last_failure_reason'] = str(reason)
            self._status['retry_not_before'] = 0.0
        self._update_client_status(ClientStatus.UNAVAILABLE)

    def _is_schedulable_for_demand(self, now: Optional[float] = None) -> bool:
        """是否可承接真实请求；OPEN 只有退避到期后才返回 True。"""
        with self._lock:
            if self._status['status'] == ClientStatus.UNAVAILABLE:
                return False
            circuit_state = self._status['circuit_state']
            if circuit_state in (CircuitState.QUARANTINED, CircuitState.HALF_OPEN):
                return False
            if circuit_state == CircuitState.OPEN:
                return (time.time() if now is None else now) >= self._status['retry_not_before']
            return True

    def _recovery_delay(self, now: Optional[float] = None) -> Optional[float]:
        """返回距离按需恢复窗口的秒数；非 OPEN 状态没有恢复计时。"""
        with self._lock:
            if self._status['circuit_state'] != CircuitState.OPEN:
                return None
            return max(0.0, self._status['retry_not_before'] - (
                time.time() if now is None else now))

    def _reserve_recovery_trial(self) -> bool:
        """调度阶段预留唯一半开试运行；实际 chat 才会标记 started。"""
        with self._lock:
            if (self._status['circuit_state'] == CircuitState.OPEN
                    and time.time() >= self._status['retry_not_before']):
                self._set_circuit_state_locked(CircuitState.HALF_OPEN)
                self._status['recovery_trial_started'] = False
                return True
            return False

    def validate_response(self, response: Dict[str, Any], expected_content: Optional[str] = None) -> Optional[str]:
        """
        Validates the content of the Chat response for business logic checks or health checks.

        Usage:
            if error := client.validate_response(response, expected_content="JSON"):
                client.complain_error(error)
                print(f"Client {client.name} failed: {error}")
                # Trigger retry logic...
            else:
                print("Success:", response['choices'][0]['message']['content'])

        Args:
            response: The dictionary returned by the chat() method (or the 'data' field of APIResult).
            expected_content: (Optional) Expected string to appear in the response for simple keyword validation.

        Returns:
            Optional[str]: Returns None if validation passes; otherwise, returns the error reason string.
                           The returned value can be passed directly to complain_error().
        """
        # 1. Check if the input is already an error response from chat()
        if 'error' in response:
            # Note: error_count is handled by chat() / _handle_unified_error
            return f"API Internal Error: {response['message']}"

        # 2. Check basic structure (choices)
        choices = response.get('choices', [])
        if not choices:
            return "Invalid response structure: 'choices' is empty"

        # 3. Check for empty content
        first_content = choices[0].get('message', {}).get('content', '')
        if not first_content:
            return "Response content is empty"

        # 4. (Optional) Check business keywords
        if expected_content and expected_content not in first_content:
            return f"Content validation failed: '{expected_content}' not found in response"

        # 5. (Optional) Could check finish_reason here if necessary (e.g., if 'length' is an error)
        # finish_reason = choices[0].get('finish_reason')
        # if finish_reason == 'length':
        #     return "Response truncated (length limit)"

        return None  # All good

    def complain_error(self, reason: str = "Unspecified external error"):
        """
        Interface for external parties to manually report an error.
        Used when the API call succeeded (HTTP 200) but the returned content
        did not meet expectations (e.g., logic error, format error).
        """
        logger.warning(f"Client {self.name} received external complaint: {reason}")

        self._record_transient_failure(reason)

    # =========================================================================
    # Metrics & Health Interface (Stubs)
    # =========================================================================
    # Note: The BaseAIClient provides NO built-in statistics tracking.
    # To enable usage tracking, quotas, and balance checks, your subclass
    # must inherit from 'ClientMetricsMixin' alongside this base class.
    # =========================================================================

    def record_usage(self, usage_data: Dict[str, Any]):
        """
        Records usage statistics (e.g., tokens, cost) for this request.

        [STUB IMPLEMENTATION]
        By default, this method does nothing.

        To enable functionality:
            Inherit from `ClientMetricsMixin`. It will override this method to
            accumulate stats (using Counter) and trigger quota checks.

        Args:
            usage_data (Dict[str, Any]): A dictionary of usage deltas.
                Standard keys used by the Mixin include:
                - 'prompt_tokens' (int)
                - 'completion_tokens' (int)
                - 'total_tokens' (int)
                - 'cost_usd' (float)
        """
        # Intentionally left empty to serve as an interface.
        pass

    def calculate_health(self) -> float:
        """
        Calculates the abstract health score of the client (0.0 to 100.0).

        [STUB IMPLEMENTATION]
        Returns 100.0 (Fully Healthy) by default.

        To enable functionality:
            Inherit from `ClientMetricsMixin`. It will implement logic to return
            lower scores based on exhausted quotas or low balances.

        Returns:
            float: Always 100.0 unless overridden.
        """
        return 100.0

    def get_standardized_metrics(self) -> List[Dict[str, Any]]:
        """
        Retrieves standardized metric details for reporting and health calculation.
        Used by the Manager to display quota progress bars or balance alerts.

        [STUB IMPLEMENTATION]
        Returns an empty list by default.

        To enable functionality:
            Inherit from `ClientMetricsMixin`. It will return structured data like:
            [{'type': 'USAGE_LIMIT', 'current': 500, 'target': 1000}, ...]

        Returns:
            List[Dict]: Empty list unless overridden.
        """
        return []

    def get_budget_decision(self) -> BudgetDecision:
        """返回本地预算策略的准入判断。

        用量统计是可选能力：没有 mixin、没有余额接口或 Harness 未上报 usage 时，
        均以空数据交给默认 ``unknown`` 策略，不能因此排除 Client。
        """
        usage = {}
        usage_getter = getattr(self, 'get_budget_usage', None)
        if not callable(usage_getter):
            usage_getter = getattr(self, 'get_usage_stats', None)
        if callable(usage_getter):
            try:
                usage = usage_getter() or {}
            except Exception:
                usage = {}
        return self.budget_policy.evaluate(usage)

    def can_accept_workload(
            self, *, estimated_input_tokens: Optional[int] = None,
            max_tokens: Optional[int] = None,
    ) -> bool:
        """请求级容量预检；无限额 Client 默认接受。"""
        return True

    # ---------------------------------------- Not for user ----------------------------------------

    def set_event_sink(self, sink_callable):
        """兼容接口：替换当前所有事件订阅者。"""
        self.event_sink = sink_callable
        self._event_sinks = [sink_callable] if callable(sink_callable) else []

    def add_event_sink(self, sink_callable):
        """追加事件订阅者，使状态日志和调用观测可以同时工作。"""
        if not callable(sink_callable):
            raise TypeError("event sink 必须可调用")
        if sink_callable not in self._event_sinks:
            self._event_sinks.append(sink_callable)
        if self.event_sink is None:
            self.event_sink = sink_callable

    def set_observation_context(self, **context: Any) -> None:
        """设置不含凭据的通用观测标签。"""
        self.observation_context.update({
            str(key): value for key, value in context.items() if value is not None
        })

    def _is_busy(self) -> bool:
        """Check if client is currently in use."""
        with self._lock:
            return self._status['in_use']

    def _acquire(self, force: bool = False) -> bool:
        """
        Attempt to acquire the client for use.

        Returns:
            bool: True if acquired successfully
        """
        with self._lock:
            if self._status['acquired']:
                return False
            if not force and self._status['status'] == ClientStatus.UNAVAILABLE:
                return False

            self._status['acquired'] = True
            self._status['acquire_count'] += 1
            self._status['last_acquired'] = time.time()

            return True

    def _release(self):
        """Release the client after use."""
        with self._lock:
            self._status['acquired'] = False
            self._status['last_released'] = time.time()
            if (self._status['circuit_state'] == CircuitState.HALF_OPEN
                    and not self._status['recovery_trial_started']):
                # 已预留但调用方没有执行 chat；立即归还恢复资格，不把 Client 卡死。
                self._status['retry_not_before'] = time.time()
                self._set_circuit_state_locked(CircuitState.OPEN)

    def _is_acquired(self) -> bool:
        with self._lock:
            return self._status['acquired']

    def _test_and_update_status(self) -> bool:
        """
        Refactored: Uses validate_response to standardize health checks.
        """
        try:
            # 1. Initiate test chat
            # chat() internally handles status switching based on APIResult
            result = self.chat(
                messages=[{"role": "user", "content": self.test_prompt}],
                max_tokens=100,
                is_health_check=True
            )

            # chat() returns a final response dictionary
            if 'error' in result:
                # Error count and status update are handled by chat's error logic.
                return False

            # 2. Validate response logic
            error_reason = self.validate_response(result, expected_content=self.expected_response)

            if error_reason:
                # 3. If validation fails, manually complain
                # This increases error_count and sets status to ERROR
                self.complain_error(f"Self-test failed: {error_reason}")
                return False

            # 4. Validation passed
            # Status should already be AVAILABLE from _handle_llm_response,
            # but we explicitly reset the counter for a clean slate.
            self._reset_error_count()
            self._update_client_status(ClientStatus.AVAILABLE)
            return True

        except Exception as e:
            # Catches errors in the testing routine itself, not the API call
            self.complain_error(f"Exception during self-test: {e}")
            return False
        finally:
            with self._lock:
                self._status['last_test'] = time.time()

    def _reset_error_count(self):
        with self._lock:
            self._status['error_count'] = 0

    def _increase_error_count(self):
        with self._lock:
            self._status['error_count'] += 1
            self._status['error_sum'] += 1

    def _update_client_status(self, new_status: ClientStatus):
        """Update client status with thread safety."""
        with self._lock:
            old_status = self._status['status']
            self._status['status'] = new_status
            self._status['status_last_updated'] = 0.0 if new_status == ClientStatus.UNKNOWN else time.time()

            if new_status in (ClientStatus.AVAILABLE, ClientStatus.UNKNOWN):
                self._status['retry_not_before'] = 0.0
                self._status['last_failure_reason'] = None
                self._set_circuit_state_locked(CircuitState.CLOSED)
            elif new_status == ClientStatus.UNAVAILABLE:
                self._status['retry_not_before'] = 0.0
                self._set_circuit_state_locked(CircuitState.QUARANTINED)

            if old_status != new_status:
                self._emit_event({
                    "type": "status_change",
                    "ts": time.time(),
                    "client_name": self.name,
                    "old_status": str(old_status),
                    "new_status": str(new_status),
                    # Optional: pass self so logger can derive idle state accurately
                    "_client_obj": self
                })
                logger.info(f"Client {self.name} status changed from {old_status} to {new_status}")

    def _emit_event(self, event: Dict[str, Any]):
        """Best-effort event emission; never break core logic."""
        payload = {**self.observation_context, **event}
        sinks = list(self._event_sinks)
        if not sinks and callable(self.event_sink):
            sinks = [self.event_sink]
        for sink in sinks:
            try:
                sink(payload)
            except Exception:
                pass

    # ---------------------------------------- Error Handling (Unified) ----------------------------------------

    def _handle_unified_error(self, error: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handles the structured error result from the underlying API_CORE.
        """
        error_type = error.get('type')
        error_code = error.get('code', '')  # 确保默认为空字符串以便进行 in 判断
        message = error.get('message', 'No detail message provided.')

        # 默认归类为 recoverable (可重试)，但在下面会被修正
        error_category = 'recoverable'

        # --- Map API_CORE's classification to BaseAIClient's state update strategy ---

        if error_type == "PERMANENT":
            error_category = 'fatal'  # 永久错误，上层业务应当停止重试

            # 关键修改：区分 "内容错误(400)" 和 "账号/配置错误(401/403/404)"
            if "HTTP_400" in str(error_code):
                # 情况 A: 客户端没挂，是我的 Prompt 违规了
                # 动作: 记录日志，但【不要】把 Client 设为 UNAVAILABLE
                logger.error(
                    f"Input/Param Error ({error_code}). Client {self.name} remains active. Message: {message[:100]}...")
                # 请求已到达服务端，足以证明 Client 连通；若这是半开试运行则结束熔断。
                self._reset_error_count()
                self._update_client_status(ClientStatus.AVAILABLE)

            else:
                # 情况 B: 账号废了、找不到资源等 (401, 403, 404)
                # 动作: 这种情况下 Client 是真的不能用了
                self._mark_permanent_failure(f"{error_code}: {message}")
                logger.error(f"Permanent API Error ({error_code}): {message}")

        elif error_type == "BAD_REQUEST":
            # 请求内容/参数错误 (如 400 敏感词、JSON 结构错误)
            # 动作: Client 是健康的，状态不变、错误计数不变；但换 Client 重试无意义，标记 fatal
            error_category = 'fatal'
            logger.error(
                f"Input/Param Error ({error_code}). Client {self.name} remains active. Message: {message[:100]}...")
            self._reset_error_count()
            self._update_client_status(ClientStatus.AVAILABLE)

        elif error_type in ["TRANSIENT_SERVER", "TRANSIENT_NETWORK"]:
            # 瞬时错误 (5xx, Network)
            error_category = 'recoverable'
            # 达到阈值后进入按需熔断，不发送额外健康检查。
            retry_after = error.get('retry_after_sec', error.get('retry_after'))
            self._record_transient_failure(
                f"{error_code}: {message}", retry_after_sec=retry_after)
            logger.warning(f"Transient API Error ({error_code}): {message}")

        else:
            # 未知错误，保守处理
            error_category = 'recoverable'
            self._record_transient_failure(f"{error_type}/{error_code}: {message}")
            logger.error(f"Unknown API Error Type ({error_type}): {message}")

        return {
            'error': 'unified_api_error',
            'error_type': error_category,  # fatal: 告诉上层别试了; recoverable: 告诉上层换个 Client 试试
            'api_error_code': error_code,
            'api_error_type': error_type,
            'message': message
        }

    def _handle_exception(self, exception: Exception) -> Dict[str, Any]:
        """
        Handles unexpected exceptions occurring outside of the API call process
        (e.g., internal logic error, state locking failure).

        Note: Network/HTTP exceptions are now handled by API_CORE and mapped via _handle_unified_error.
        """
        error_message = str(exception)

        # Classify the exception (mainly looking for internal logic errors now)
        if isinstance(exception, (ValueError, TypeError)):
            # Parameter error or structure mismatch - potential programming error
            error_type = 'fatal'
            logger.error(f"Parameter error (fatal): {error_message}")
            self._mark_permanent_failure(error_message)

        else:
            # Other unknown exceptions
            error_type = 'recoverable'
            logger.error(f"Unexpected internal error: {error_message}")
            self._record_transient_failure(error_message)

        return {
            'error': 'internal_exception',
            'error_type': error_type,
            'exception_type': type(exception).__name__,
            'message': error_message
        }

    def _handle_llm_response(self, response: Dict[str, Any], original_messages: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Handles successful LLM response (status 200/success=True in APIResult),
        checks for business logic errors, and records usage.
        """
        try:
            choices = response.get('choices', [])
            if not choices:
                # Protocol error: API claimed success but returned empty choices.
                self._record_transient_failure("empty_response")
                return {
                    'error': 'empty_response',
                    'error_type': 'recoverable',
                    'message': 'API returned empty choices array despite success status'
                }

            first_choice = choices[0]
            finish_reason = first_choice.get('finish_reason')

            # 'length' and 'content_filter' are normal operational outcomes, not client errors.
            if finish_reason == 'length':
                logger.warning(f"Client {self.name}: Response truncated due to length.")
            elif finish_reason == 'content_filter':
                logger.warning(f"Client {self.name}: Response triggered content filter.")

            try:
                # Record token usage
                if usage_data := response.get('usage', {}):
                    usage_data['request_count'] = 1
                    self.record_usage(usage_data)
            except Exception:
                pass  # Ignore usage recording failures

            # If the response was successfully processed, the client is healthy
            self._reset_error_count()
            self._update_client_status(ClientStatus.AVAILABLE)

            return response

        except Exception as e:
            logger.error(f"Error processing LLM response: {e}")
            # Failure in the processing logic itself
            self._record_transient_failure(f"response_processing_error: {e}")
            return {
                'error': 'response_processing_error',
                'error_type': 'recoverable',
                'message': f'Failed to process LLM response: {str(e)}'
            }

    # ---------------------------------------- Abstractmethod ----------------------------------------

    @abstractmethod
    def get_model_list(self) -> Dict[str, Any]:
        pass

    @abstractmethod
    def get_current_model(self) -> str:
        """
        Return the name of the model currently being used.
        Subclasses should override this if they support multiple models or rotation.
        """
        pass

    @abstractmethod
    def get_api_base_url(self) -> str:
        pass

    @abstractmethod
    def _chat_completion_sync(self,
                              messages: List[Dict[str, str]],
                              model: Optional[str] = None,
                              temperature: float = 0.7,
                              max_tokens: int = 4096,
                              is_health_check: bool = False) -> APIResult:  # <-- Changed return type to APIResult
        """
        Subclass must implement this, calling the API_CORE and returning its structured result.
        """
        pass


# ----------------------------------------------------------------------------------------------------------------------

class AIClientManager:
    """
    Management framework for AI clients with priority-based selection,
    health monitoring, and automatic client management.
    """

    def __init__(self, base_check_interval_sec: int = 60, first_check_delay_sec: int = 10,
                 state_logger=None, call_observer=None):
        """
        Initialize client manager.

        Args:
            base_check_interval_sec: 已弃用，仅为旧配置兼容保留。
            first_check_delay_sec: 已弃用；启动时不再主动检查 Client。
        """
        self.clients = []  # List of BaseAIClient instances

        # Map user_name to their acquired client info
        # Structure: { "user_name": {"client": client_obj, "last_used": timestamp} }
        self.user_client_map: Dict[str, Dict[str, Any]] = {}

        # 分组并发限制配置 { 'group_id': max_concurrent_limit }
        self.group_limits: Dict[str, int] = {}

        self._lock = threading.RLock()
        self._availability = threading.Condition(self._lock)
        self.monitor_thread = None
        self.monitor_running = False

        # 保留旧构造参数供外部配置平滑升级，但不得据此发起定时网络请求。
        self.base_check_interval_sec = base_check_interval_sec
        self.first_check_delay_sec = first_check_delay_sec

        self.state_logger = state_logger
        self.call_observer = call_observer

        # Client 配置热重载只替换池内容，不替换 Manager 本身。这样所有已经注入
        # Manager 的业务组件都保持有效；generation 仅供控制面确认切换结果。
        self._pool_generation = 0
        self._retired_clients: Dict[int, Any] = {}

    def register_client(self, client: Any):
        """
        Register a new AI client.
        """
        with self._lock:
            self.clients.append(client)
            # Sort by priority (lower number = higher priority)
            # This ensures get_available_client always picks the best one first.
            self.clients.sort(key=lambda x: x.priority)

            try:
                if self.state_logger:
                    self.state_logger.attach_client(client)
            except Exception:
                pass
            try:
                if self.call_observer:
                    self.call_observer.attach_client(client)
            except Exception:
                pass

            logger.info(f"Registered client: {getattr(client, 'name', 'Unknown')}")
            self._availability.notify_all()

    def set_group_limit(self, group_id: str, limit: int):
        with self._lock:
            self.group_limits[group_id] = limit
            logger.info(f"Set concurrency limit for group '{group_id}' to {limit}")
            self._availability.notify_all()

    def replace_client_pool(self, clients: Any,
                            group_limits: Dict[str, int]) -> Dict[str, Any]:
        """原子替换可调度 Client 池，并保留在途任务的旧 Client 引用。

        新 Client 必须在调用本方法前完成构造和配置校验。替换期间持有 Manager
        的条件锁，因此调度方只会看到完整的旧池或完整的新池，不会观察到空窗。
        ``user_client_map`` 不在这里清空：已取得旧 Client 的任务仍可正常结束并
        通过 ``release_client`` 释放它。
        """
        new_clients = list(clients.values()) if isinstance(clients, dict) else list(clients)
        new_clients.sort(key=lambda item: item.priority)
        new_limits = dict(group_limits)

        with self._availability:
            old_clients = list(self.clients)
            for client in new_clients:
                try:
                    if self.state_logger:
                        self.state_logger.attach_client(client)
                except Exception:
                    logger.exception("Failed to attach state logger to reloaded client %s",
                                     getattr(client, 'name', 'Unknown'))
                try:
                    if self.call_observer:
                        self.call_observer.attach_client(client)
                except Exception:
                    logger.exception("Failed to attach call observer to reloaded client %s",
                                     getattr(client, 'name', 'Unknown'))

            self.clients = new_clients
            self.group_limits = new_limits
            self._pool_generation += 1
            active_old = sum(
                1 for client in old_clients
                if any(info.get('client') is client for info in self.user_client_map.values())
            )
            active_old_ids = {
                id(info.get('client')) for info in self.user_client_map.values()
            }
            new_client_ids = {id(client) for client in new_clients}
            retired_now = []
            for client in old_clients:
                if id(client) in new_client_ids:
                    continue
                if id(client) in active_old_ids:
                    self._retired_clients[id(client)] = client
                else:
                    retired_now.append(client)
            self._availability.notify_all()

        for client in retired_now:
            self._dispose_client(client)

        logger.info(
            "AI Client pool reloaded: generation=%d, old=%d, new=%d, "
            "old_inflight=%d, group_limits=%d",
            self._pool_generation, len(old_clients), len(new_clients),
            active_old, len(new_limits),
        )
        return {
            "generation": self._pool_generation,
            "old_client_count": len(old_clients),
            "client_count": len(new_clients),
            "old_inflight_count": active_old,
            "group_limit_count": len(new_limits),
        }

    def wait_for_available_client(self,
                                  user_name: str,
                                  timeout: Optional[float] = None,
                                  cancel_event: Optional[threading.Event] = None,
                                  **selection_kwargs) -> Optional[BaseAIClient]:
        """阻塞等待一个可用客户端；客户端释放时立即唤醒，超时仅作为状态检查兜底。"""
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative or None")

        deadline = None if timeout is None else time.monotonic() + timeout
        with self._availability:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                client = self.get_available_client(user_name, **selection_kwargs)
                if client is not None:
                    return client

                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return None
                recovery_delay = self._next_recovery_delay(**selection_kwargs)
                wait_for = remaining
                if recovery_delay is not None:
                    # 避免 0 秒忙轮询；到期后重新选路并只放行一个真实请求。
                    recovery_delay = max(0.01, recovery_delay)
                    wait_for = recovery_delay if wait_for is None else min(wait_for, recovery_delay)
                self._availability.wait(wait_for)

    def _next_recovery_delay(self, target_group_id: str = None,
                             target_client_name: str = None,
                             allow_private: bool = False,
                             **_: Any) -> Optional[float]:
        """计算当前选择范围内最近的按需恢复窗口，不执行任何网络请求。"""
        now = time.time()
        delays = []
        for client in self.clients:
            if target_client_name and getattr(client, 'name', '') != target_client_name:
                continue
            if target_group_id and getattr(client, 'group_id', None) != target_group_id:
                continue
            visibility = getattr(client, 'visibility', ClientVisibility.PUBLIC)
            if not target_client_name:
                if visibility == ClientVisibility.NAME_ONLY:
                    continue
                if visibility == ClientVisibility.PRIVATE and not allow_private and not target_group_id:
                    continue
            if not client.get_budget_decision().allowed:
                continue
            schedule = getattr(client, 'availability_schedule', None)
            if schedule is not None:
                try:
                    decision = schedule.evaluate(now)
                    if not decision.allowed:
                        delay = schedule.seconds_until_change(now)
                        if delay is not None:
                            delays.append(delay)
                        continue
                except Exception:
                    logger.exception(
                        "AI Client availability schedule evaluation failed: %s",
                        getattr(client, 'name', 'Unknown'))
                    continue
            delay = client._recovery_delay(now)
            if delay is not None:
                delays.append(delay)
        return min(delays) if delays else None

    def notify_waiters(self) -> None:
        """唤醒客户端等待者，供停机或外部调度状态变化时使用。"""
        with self._availability:
            self._availability.notify_all()

    def get_scheduling_capacity(self,
                                target_group_id: str = None,
                                allow_private: bool = False,
                                estimated_input_tokens: Optional[int] = None,
                                max_tokens: Optional[int] = None) -> int:
        """返回自动调度可使用的最大并发槽数（客户端数与分组上限的交集）。"""
        with self._lock:
            group_counts: Dict[Optional[str], int] = {}
            for client in self.clients:
                if not self._is_schedule_available(client):
                    continue
                if not client._is_schedulable_for_demand():
                    continue
                if not client.get_budget_decision().allowed:
                    continue
                if not client.can_accept_workload(
                        estimated_input_tokens=estimated_input_tokens,
                        max_tokens=max_tokens):
                    continue
                visibility = getattr(client, "visibility", None)
                if visibility == ClientVisibility.NAME_ONLY:
                    continue
                if visibility == ClientVisibility.PRIVATE and not allow_private and not target_group_id:
                    continue
                group_id = getattr(client, "group_id", None)
                if target_group_id and group_id != target_group_id:
                    continue
                group_counts[group_id] = group_counts.get(group_id, 0) + 1

            capacity = 0
            for group_id, count in group_counts.items():
                limit = self.group_limits.get(group_id)
                capacity += min(count, limit) if limit is not None else count
            return capacity

    def get_available_client(self,
                             user_name: str,
                             request_change: bool = False,
                             target_group_id: str = None,
                             target_client_name: str = None,
                             allow_private: bool = False,
                             estimated_input_tokens: Optional[int] = None,
                             max_tokens: Optional[int] = None,
                             avoid_client_names: Optional[set[str]] = None,
                             required_tags: Optional[set[str]] = None,
                             ) -> Optional[BaseAIClient]:
        """
        Selects and acquires an *available* AI client for a given user, with optional
        constraints (by name / by group) and allocation policy support (PUBLIC/PRIVATE/NAME_ONLY).

        This API is designed for resource-managed client pools: it not only *selects* a client,
        but also *acquires* it (client._acquire) and records the allocation in `user_client_map`.

        --------------------------------------------------------------------
        Key Concepts
        --------------------------------------------------------------------
        1) "Available" means ALL of the following:
           - Client is not UNAVAILABLE
           - Client is not in a disqualified ERROR state (error_count threshold)
           - Client budget policy admits the request (only explicit hard limits block)
           - Client is not busy and can be acquired (not _is_busy(), and _acquire() succeeds)
           - Group concurrency limit is not violated (unless swapping within the same group)

        2) Allocation Policy (visibility):
           - PUBLIC: participates in normal auto selection
           - PRIVATE: excluded from auto selection unless explicitly allowed
           - NAME_ONLY: excluded from auto selection; only retrievable by explicit name targeting

           Note: visibility is enforced in the condition-based selection path.
                 When `target_client_name` is provided, it is treated as explicit authorization
                 to retrieve the named client (even if PRIVATE/NAME_ONLY), but the client must
                 still satisfy "available" checks.

        --------------------------------------------------------------------
        Precedence / Selection Rules
        --------------------------------------------------------------------
        Priority of constraints:
        (A) target_client_name (highest precedence, explicit selection)
            - If provided, the manager attempts to acquire *that exact client* by name.
            - In this path, `target_group_id` and `allow_private` are not used for candidate filtering,
              because the candidate is already uniquely identified.
            - However, the named client must still pass availability checks:
              status/health/busy/acquire, and group concurrency limits.
            - If the user already holds that client, it will be returned and its last_used refreshed.

        (B) condition-based selection (normal path)
            - If target_client_name is not provided:
                - Optionally filter by target_group_id
                - Enforce visibility rules (PRIVATE requires allow_private or explicit group targeting)
                - Honor request_change (exclude the current client's reuse as a candidate)
                - Choose the best available client by priority order (lower priority number first)

        request_change behavior:
          - Indicates a preference to switch away from the current client.
          - In the condition-based path, the current client is excluded when request_change=True.
          - In the name-targeted path, explicit `target_client_name` overrides request_change
            (i.e., name targeting wins, since it is an explicit user intent).

        --------------------------------------------------------------------
        Group Concurrency Limits and Swap Semantics
        --------------------------------------------------------------------
        Group limits enforce max concurrent acquisitions per group_id.
        The implementation supports "swap" logic:
          - When replacing a client's allocation within the same group, we do not count the
            current user's held slot against the limit for selecting a replacement, so users can
            switch clients without temporarily exceeding the limit.

        --------------------------------------------------------------------
        Args:
            user_name:
                Identifier for the requester. Used as key in `user_client_map`.
            request_change:
                If True, the user's current client (if any) will not be selected in the condition-based path.
                (Explicit name targeting overrides this preference.)
            target_group_id:
                If set (and target_client_name is not set), only clients in this group are considered.
            target_client_name:
                If set, strictly selects the client with this name (explicit selection path).
            allow_private:
                If True, PRIVATE clients are allowed to participate in the condition-based selection path.
                Does not affect the explicit name path (name targeting is already explicit authorization).

        Returns:
            Optional[BaseAIClient]:
                A client that has been acquired and allocated to the user, or None if no suitable client
                can be found/acquired under the given constraints.

        Thread-Safety:
            This method is protected by the manager's lock to ensure consistent allocation records
            and to prevent races in concurrent acquisition/swap operations.
        """
        if not user_name:
            logger.error("user_name is required to get a client.")
            return None

        with self._lock:
            # 1. Retrieve current allocation
            current_allocation = self.user_client_map.get(user_name)
            current_client = current_allocation['client'] if current_allocation else None

            # 2. 热重载后旧 Client 可能仍承载在途调用。即使同一 user_name 意外
            # 再次请求，也不能替它释放物理锁；原调用完成后会走 release_client。
            if current_client and current_client not in self.clients:
                return None

            # 仅清理由当前池自身判定为不可用的分配。
            if current_client and current_client.get_status('status') in [
                    ClientStatus.ERROR, ClientStatus.UNAVAILABLE]:
                self._release_user_resources(user_name)
                current_client = None

            # 3. Calculate Group Usage
            # If request_change is True, we treat the current user as "not holding a slot"
            # for the purpose of finding a replacement (Swap Logic).
            current_group_usage = {}
            for u_name, info in self.user_client_map.items():
                client_in_use = info['client']

                # Logic adjustment for request_change:
                # If this is the current user AND they want to change, do not count their
                # current client towards the group limit. This allows swapping within a full group.
                if request_change and u_name == user_name:
                    continue

                gid = getattr(client_in_use, 'group_id', None)
                if gid:
                    current_group_usage[gid] = current_group_usage.get(gid, 0) + 1

            if target_client_name:
                return self._get_available_client_by_name(
                    user_name, target_client_name, current_client, current_group_usage,
                    estimated_input_tokens, max_tokens)
            return self._get_available_client_by_conditions(
                user_name, request_change, target_group_id, allow_private,
                current_client, current_group_usage, estimated_input_tokens,
                max_tokens, avoid_client_names or set(), required_tags or set())

    def _get_available_client_by_name(self,
                                      user_name: str,
                                      target_client_name: str,
                                      current_client,
                                      current_group_usage,
                                      estimated_input_tokens: Optional[int],
                                      max_tokens: Optional[int],
                                      ) -> Optional[BaseAIClient]:
        client = self.get_client_by_name(target_client_name)
        if not client:
            return None

        client_name = getattr(client, 'name', '')
        gid = getattr(client, 'group_id', None)
        client_status = client.get_status('status')

        # Runtime state and explicit budget policy are independent gates.
        if not self._is_schedule_available(client):
            return None
        if not client._is_schedulable_for_demand():
            return None
        budget_decision = client.get_budget_decision()
        if not budget_decision.allowed:
            # 预算/额度门禁是正常调度分支；上层会输出节流后的容量摘要。
            # 逐 Client 原因只在 DEBUG 保留，避免每轮等待刷屏。
            logger.debug("Skipping client %s: %s", client_name, budget_decision.reason)
            return None
        if not client.can_accept_workload(
                estimated_input_tokens=estimated_input_tokens,
                max_tokens=max_tokens):
            return None

        # If user already holds this client, keep it (even if request_change=True, we treat name as override)
        if client is current_client:
            self.user_client_map[user_name]['last_used'] = time.time()
            return client

        # Group concurrency limit (allow swap within same group)
        if gid in self.group_limits:
            limit = self.group_limits[gid]
            current_count = current_group_usage.get(gid, 0)

            # If user already holds a client in the same group, switching won't increase group usage.
            if current_client and getattr(current_client, "group_id", None) == gid:
                current_count -= 1

            if current_count >= limit:
                return None

        # Acquire busy check
        if client._is_busy():
            return None
        if not client._acquire():
            return None
        client._reserve_recovery_trial()

        # Switch from old client if exists
        if current_client:
            self._release_client_core(current_client)

        self.user_client_map[user_name] = {"client": client, "last_used": time.time()}
        logger.info(f"User {user_name} acquired client by name: {client_name}")
        return client

    def _get_available_client_by_conditions(self,
                                            user_name: str,
                                            request_change: bool,
                                            target_group_id: str,
                                            allow_private: bool,
                                            current_client,
                                            current_group_usage,
                                            estimated_input_tokens: Optional[int],
                                            max_tokens: Optional[int],
                                            avoid_client_names: set[str],
                                            required_tags: Optional[set[str]] = None,
                                            ) -> Optional[BaseAIClient]:
        # Soft budget limits keep the client available but rank it behind normal candidates.
        candidates = sorted(
            self.clients,
            key=lambda candidate: (
                getattr(candidate, "name", "") in avoid_client_names,
                self._client_scheduling_key(candidate),
            ),
        )
        for client in candidates:
            client_name = getattr(client, 'name', '')
            client_status = client.get_status('status')
            gid = getattr(client, 'group_id', None)

            # --- FILTER: Visibility / Allocation Policy ---
            vis = getattr(client, "visibility", None)

            if vis == ClientVisibility.NAME_ONLY:
                # 没有 target_client_name 的情况下，NAME_ONLY 永远不参与自动分配
                continue
            if vis == ClientVisibility.PRIVATE and not allow_private and not target_group_id:
                # PRIVATE 默认不参与；除非 allow_private=True 或者你认为“指定 group 也算显式选择”
                continue

            # --- FILTER: Target Group ---
            if target_group_id and gid != target_group_id:
                continue

            # --- FILTER: Required Tags（能力/敏感性标签，如 low_sensitivity） ---
            if required_tags and not set(required_tags).issubset(
                    getattr(client, 'tags', frozenset())):
                continue

            # --- FILTER: Request Change (Exclude Current) ---
            # If user explicitly wants a change, the current client is not a candidate.
            if request_change and client is current_client:
                continue

            # --- Standard Health Checks ---
            if not self._is_schedule_available(client):
                continue
            if not client._is_schedulable_for_demand():
                continue

            budget_decision = client.get_budget_decision()
            if not budget_decision.allowed:
                logger.debug("Skipping client %s: %s", client_name, budget_decision.reason)
                continue
            if not client.can_accept_workload(
                    estimated_input_tokens=estimated_input_tokens,
                    max_tokens=max_tokens):
                continue

            # --- FILTER: Group Concurrency Limits ---
            # Logic: If it is the current user's client, they already hold the slot (limit ignored).
            # BUT if request_change is True, we already skipped 'current_client' above,
            # so we will treat every candidate as a 'new' acquisition subject to limits.
            is_current_users_client = (client is current_client)

            if not is_current_users_client and gid in self.group_limits:
                limit = self.group_limits[gid]
                current_count = current_group_usage.get(gid, 0)

                if current_count >= limit:
                    continue

            # --- SELECTION LOGIC ---

            # Case A: We found the client currently held by this user.
            # (We only reach here if request_change is False, because of the filter above)
            if client is current_client:
                self.user_client_map[user_name]['last_used'] = time.time()
                logger.debug(f"User {user_name} keeps current client: {client.name}")
                return client

            # Case B: We found a free client (or the specific target requested).
            if not client._is_busy():
                # Attempt to acquire
                if client._acquire():
                    client._reserve_recovery_trial()
                    # Release old client if exists
                    if current_client:
                        self._release_client_core(current_client)
                        logger.info(f"User {user_name} switching from {current_client.name} to {client.name}")

                    # Update map
                    self.user_client_map[user_name] = {
                        "client": client,
                        "last_used": time.time()
                    }
                    logger.info(f"User {user_name} acquired client: {client.name}")
                    return client

        # End of Loop: No suitable client found.
        # If target_client_name was set, it means that specific client is unavailable.
        # If request_change was True, it means no OTHER client is available.
        return None

    @staticmethod
    def _client_scheduling_key(client: BaseAIClient):
        """预算软限制只影响候选排序，绝不伪装成运行时故障。"""
        decision = client.get_budget_decision()
        multiplier = max(0.0, min(1.0, decision.ranking_multiplier))
        # 优先级数值越小越优先。软限额到达后施加足够大的本地惩罚，
        # 但在它是唯一可用 Client 时仍会被选中。
        penalty = (1.0 - multiplier) * 1000.0
        pressure_getter = getattr(client, 'get_scheduling_pressure', None)
        try:
            pressure = max(0.0, min(1.0, float(pressure_getter()))) \
                if callable(pressure_getter) else 0.0
        except Exception:
            pressure = 0.0
        # 配额压力只作同优先级微调；连续业务校验失败则允许跨优先级避让。
        runtime_penalty = 10000.0 if client.get_status('status') == ClientStatus.ERROR else 0.0
        quality_score = float(client.get_status('quality_score') or 0.0)
        quality_streak = int(client.get_status('consecutive_quality_failures') or 0)
        quality_penalty = (100.0 - quality_score) + quality_streak * 10.0
        if 'free_preferred' in (getattr(client, 'tags', None) or ()):
            # 仅衰减业务质量对排序的影响，原始质量分、熔断与预算不变。
            last = client.get_status('quality_feedback_at')
            if last is not None:
                age = max(0.0, time.monotonic() - last)
                window = 600.0 if quality_streak >= 2 else 300.0
                if quality_streak < 2:
                    quality_penalty *= 0.4
                quality_penalty *= max(0.0, 1.0 - age / window)
        return (getattr(client, 'priority', CLIENT_PRIORITY_NORMAL)
                + penalty + runtime_penalty + quality_penalty + pressure * 0.01)

    @staticmethod
    def _is_schedule_available(client: BaseAIClient, now: Any = None) -> bool:
        """检查 Client 的外部时间窗；未配置时始终允许。"""
        schedule = getattr(client, 'availability_schedule', None)
        if schedule is None:
            return True
        try:
            return bool(schedule.evaluate(now).allowed)
        except Exception:
            # 配置装配阶段已经严格校验；运行期若自定义策略异常则 fail closed，
            # 只隔离该 Client，不让异常逃逸到 IIS worker。
            logger.exception("AI Client availability schedule evaluation failed: %s",
                             getattr(client, 'name', 'Unknown'))
            return False

    def release_client(self, client: BaseAIClient | str):
        """
        Release the client currently held by the specified user.
        This should be called when the user session ends or they want to free resources.
        """
        retired_clients = []
        with self._lock:
            keys_to_remove = [k for k, v in self.user_client_map.items() if v['client'] == client] \
                if isinstance(client, BaseAIClient) else [str(client)]
            released_clients = [
                self.user_client_map[key]['client'] for key in keys_to_remove
                if key in self.user_client_map
            ]
            for key in keys_to_remove:
                self._release_user_resources(key)
            if keys_to_remove:
                self._availability.notify_all()
            for released_client in released_clients:
                retired = self._retired_clients.pop(id(released_client), None)
                if retired is not None:
                    retired_clients.append(retired)
        for retired in retired_clients:
            self._dispose_client(retired)

    @staticmethod
    def _dispose_client(client: Any) -> None:
        """尽力释放退出调度池的 Client 资源，清理失败不进入业务调用链。"""
        close = getattr(client, 'close', None)
        if not callable(close):
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                def run_close():
                    try:
                        asyncio.run(result)
                    except Exception:
                        logger.exception("Failed to asynchronously close retired client %s",
                                         getattr(client, 'name', 'Unknown'))

                threading.Thread(
                    target=run_close,
                    name=f"AIClientDispose-{getattr(client, 'name', 'Unknown')}",
                    daemon=True,
                ).start()
        except Exception:
            logger.exception("Failed to close retired client %s",
                             getattr(client, 'name', 'Unknown'))

    def _release_client_core(self, client: Any):
        """Internal helper to release the physical client lock."""
        if hasattr(client, '_release'):
            client._release()

    def _release_user_resources(self, user_name: str):
        """Internal helper to clean up user map entries without double-releasing if client is dead."""
        if user_name in self.user_client_map:
            # We might want to attempt release just in case, usually safe
            client = self.user_client_map[user_name]['client']
            self._release_client_core(client)
            del self.user_client_map[user_name]

    def get_client_stats(self) -> Dict[str, Any]:
        """
        Get comprehensive statistics about all clients.
        Enhancements: Added error rates, hold durations, and detailed timing.
        """
        with self._lock:
            now = time.time()

            # 1. User Allocation Lookup
            client_to_user_info = {}
            for u_name, info in self.user_client_map.items():
                client_to_user_info[info['client']] = {
                    "user": u_name,
                    "start_time": info['last_used']  # 假设这个key存的是分配时间
                }

            # 2. Categorize Clients
            # 使用 getattr 避免 AttributeError，如果没有 status 属性则默认 UNKNOWN
            available_cnt = sum(
                1 for c in self.clients
                if c._is_schedulable_for_demand(now)
                and c.get_budget_decision().allowed
                and self._is_schedule_available(c, now)
            )
            busy_cnt = sum(1 for c in self.clients if c._is_busy())
            error_cnt_clients = sum(1 for c in self.clients if c.get_status('error_count') > 0)

            client_details = []
            for client in self.clients:
                # --- Extract Data ---
                runtime_health_score = (
                    client.calculate_health() if hasattr(client, 'calculate_health') else 100
                )
                budget_decision = client.get_budget_decision()
                schedule = getattr(client, 'availability_schedule', None)
                try:
                    schedule_detail = schedule.describe(now) if schedule else {
                        "enabled": False, "allowed": True,
                    }
                except Exception as exc:
                    schedule_detail = {
                        "enabled": True,
                        "allowed": False,
                        "reason": f"schedule_evaluation_error:{type(exc).__name__}",
                    }
                budget_policy = getattr(client, 'budget_policy', None)
                metrics_detail = client.get_standardized_metrics() if hasattr(client,
                                                                              'get_standardized_metrics') else {}
                rate_limit_getter = getattr(client, 'get_rate_limit_snapshot', None)
                rate_limit_detail = rate_limit_getter() if callable(rate_limit_getter) else None

                # Access internal status directly for raw counters
                raw_status = client._status
                quality_score = float(raw_status.get('quality_score', 100.0))
                schedulable = (
                    client._is_schedulable_for_demand(now)
                    and bool(schedule_detail.get("allowed"))
                )
                # 客户端自身健康与下游业务校验反馈是两种不同信号：
                # Availability 只描述调用链是否可用；Quality 单独统计并用于调度避让。
                health_score = round(
                    float(runtime_health_score)
                    if schedulable and budget_decision.allowed else 0.0,
                    1,
                )

                # User Info
                allocation = client_to_user_info.get(client, None)

                # --- Derived Metrics ---
                # 1. Duration (How long held or how long idle)
                duration = 0.0
                if client._is_busy() and raw_status.get('last_acquired'):
                    duration = now - raw_status['last_acquired']
                elif raw_status.get('last_released'):
                    duration = now - raw_status['last_released']

                # 2. Error Rate
                acquire_count = raw_status.get('acquire_count', 0)
                chat_count = raw_status.get('chat_count', 0)
                err_count = raw_status.get('error_count', 0)
                err_sum = raw_status.get('error_sum', 0)
                err_rate = (err_sum / chat_count * 100) if chat_count > 0 else 0.0
                feedback_count = raw_status.get('quality_feedback_count', 0)
                feedback_failure_count = raw_status.get('quality_failure_count', 0)
                feedback_success_count = max(0, feedback_count - feedback_failure_count)
                feedback_failure_rate = (
                    feedback_failure_count / feedback_count * 100
                    if feedback_count > 0 else 0.0
                )

                client_details.append({
                    "meta": {
                        "name": getattr(client, "name", "Unknown"),
                        "type": client.__class__.__name__,
                        "group_id": getattr(client, "group_id", "default"),
                        "priority": client.priority,
                        "visibility": getattr(client, "visibility", "public").value if hasattr(client, "visibility") else "public",
                    },
                    "state": {
                        "status": client.get_status('status'),
                        "circuit_state": getattr(
                            raw_status.get('circuit_state', CircuitState.CLOSED),
                            'value', str(raw_status.get('circuit_state', CircuitState.CLOSED)),
                        ),
                        "retry_not_before": raw_status.get('retry_not_before', 0.0),
                        "last_failure_reason": raw_status.get('last_failure_reason'),
                        "is_busy": client._is_busy(),
                        "health_score": health_score,
                        "runtime_health_score": runtime_health_score,
                        "quality_score": quality_score,
                        "schedulable": schedulable and budget_decision.allowed,
                        "last_active_ts": raw_status.get('status_last_updated', 0.0),
                    },
                    "budget": {
                        "mode": getattr(getattr(budget_policy, 'mode', None), 'value', 'unknown'),
                        "admitted": budget_decision.allowed,
                        "ranking_multiplier": budget_decision.ranking_multiplier,
                        "reason": budget_decision.reason,
                    },
                    "availability": schedule_detail,
                    "allocation": {
                        "held_by": allocation['user'] if allocation else None,
                        "held_since": allocation['start_time'] if allocation else None,
                        "duration_seconds": duration if allocation else 0
                    },
                    "runtime_stats": {
                        "acquire_count": acquire_count,
                        "chat_count": chat_count,
                        "error_count": err_count,
                        "error_sum": err_sum,
                        "circuit_open_count": raw_status.get('circuit_open_count', 0),
                        "error_rate_percent": round(err_rate, 1),
                        "last_chat_ts": raw_status.get('last_chat', 0),
                    },
                    "feedback_stats": {
                        "count": feedback_count,
                        "success_count": feedback_success_count,
                        "failure_count": feedback_failure_count,
                        "consecutive_quality_failures": raw_status.get(
                            'consecutive_quality_failures', 0),
                        "failure_rate_percent": round(feedback_failure_rate, 1),
                        "quality_score": quality_score,
                    },
                    "metrics": metrics_detail,
                    "rate_limit": rate_limit_detail,
                })

            # Sort: 1. By Priority (asc), 2. By Busy Status (busy first).
            # health_score 是面向运维界面的调用可用度；业务反馈质量由 feedback_stats 单列。
            client_details.sort(key=lambda x: (
                x['meta']['priority'],
                not x['state']['is_busy'],
            ))

            return {
                "summary": {
                    "timestamp": now,
                    "total_clients": len(self.clients),
                    "group_limits": self.group_limits,
                    "available": available_cnt,
                    "busy": busy_cnt,
                    "clients_with_errors": error_cnt_clients,
                    "active_users": len(self.user_client_map),
                    "system_load": f"{(busy_cnt / len(self.clients) * 100):.1f}%" if self.clients else "0%"
                },
                "clients": client_details
            }

    def get_client_by_name(self, name: str) -> Optional[BaseAIClient]:
        """Helper to find a client by name."""
        with self._lock:
            return next((c for c in self.clients if getattr(c, 'name', '') == name), None)

    def trigger_manual_check(self, client_name: str) -> bool:
        """
        Manually trigger a health check for a specific client.
        Thread-safe wrapper around the private check logic.
        """
        client = self.get_client_by_name(client_name)
        if not client:
            return False

        logger.info(f"Manual check triggered for {client_name}")
        # 尝试获取锁并执行检查
        if client._acquire(force=True):
            try:
                # 注册临时用户
                self._set_test_user(client)

                return client._test_and_update_status()
            finally:
                # 注销临时用户
                self._clear_test_user(client)
                client._release()
                self.notify_waiters()
        else:
            logger.warning(f"Could not acquire lock for {client_name} manual check")
            return False

    def set_client_status(self, client_name: str, status: ClientStatus) -> bool:
        """
        Manually force a status change for a client.
        """
        client = self.get_client_by_name(client_name)
        if not client:
            return False

        client._update_client_status(status)
        if status in (ClientStatus.AVAILABLE, ClientStatus.UNKNOWN):
            client._reset_error_count()
            self.notify_waiters()
        return True

    def get_state_logger(self):
        """Expose state logger for dashboard and external integrations."""
        return getattr(self, "state_logger", None)

    def get_call_observer(self):
        """Expose the optional generic call observer."""
        return getattr(self, "call_observer", None)

    def report_client_feedback(
            self, client: BaseAIClient, request_id: Optional[str], *,
            valid: bool, labels: Optional[Dict[str, Any]] = None,
    ) -> None:
        """回填业务校验结果，并立即影响后续客户端排序。"""
        client.record_quality_feedback(valid)
        observer = self.get_call_observer()
        if observer is not None and request_id:
            try:
                observer.feedback(request_id, valid=valid, labels=labels)
            except Exception:
                logger.exception("Failed to persist AI client quality feedback")
        self.notify_waiters()

    @staticmethod
    def format_stats_report(stats_data: Dict[str, Any]) -> str:
        """
        Formats the dict returned by get_client_stats into a readable dashboard string.
        """
        summary = stats_data.get('summary', {})
        clients = stats_data.get('clients', [])
        now = time.time()

        # --- Helpers ---
        def _time_ago(ts):
            if not ts or ts == 0: return "-"
            diff = now - ts
            if diff < 60: return f"{int(diff)}s ago"
            if diff < 3600: return f"{int(diff / 60)}m ago"
            return f"{int(diff / 3600)}h ago"

        def _progress_bar(val, max_val=100, width=10):
            percent = val / max_val
            fill = int(width * percent)
            # Visual indicator: High health = Green-ish (using characters)
            return f"[{'#' * fill}{'.' * (width - fill)}]"

        # --- Header Section ---
        lines = ["=" * 80,
                 f" AI CLIENT MANAGER DASHBOARD | {datetime.datetime.fromtimestamp(summary['timestamp']).strftime('%Y-%m-%d %H:%M:%S')}",
                 "-" * 80, f" Clients: {summary['total_clients']} | "
                           f"Avail: {summary['available']} | "
                           f"Busy: {summary['busy']} | "
                           f"Users: {summary['active_users']} | "
                           f"Load: {summary['system_load']}", "=" * 80]

        # KPIs

        # --- Table Header ---
        # Col widths: Name(15) Prio(4) Stat(10) Health(16) User/Duration(20) Stats(12)
        header = f"{'CLIENT NAME':<18} {'PRIO':<5} {'STATUS':<10} {'HEALTH':<14} {'USER / DURATION':<22} {'STATS (Acq/Err)'}"
        lines.append(header)
        lines.append("-" * 80)

        # --- Rows ---
        for c in clients:
            meta = c['meta']
            state = c['state']
            alloc = c['allocation']
            run = c['runtime_stats']

            # 1. Name & Priority
            name_str = meta['name'][:17]
            prio_str = str(meta['priority'])

            # 2. Status & Icon
            status_raw = str(state['status']).split('.')[-1]  # Get 'AVAILABLE' from enum
            status_icon = "🟢"
            if state['is_busy']: status_icon = "🟡"  # Busy
            if status_raw in ['UNAVAILABLE', 'ERROR']: status_icon = "🔴"
            status_str = f"{status_icon} {status_raw[:7]}"

            # 3. Health Bar
            health_val = state['health_score']
            health_str = f"{_progress_bar(health_val)} {int(health_val)}%"

            # 4. Allocation info
            if state['is_busy'] and alloc['held_by']:
                user_str = f"{alloc['held_by'][:10]}"
                dur_str = f"{int(alloc['duration_seconds'])}s"
                alloc_str = f"👤 {user_str:<10} ({dur_str})"
            elif state['is_busy']:
                alloc_str = "🟡 System/Busy"
            else:
                alloc_str = "⚪ Idle"

            # 5. Stats (Acquire Count / Error Count)
            stats_str = f"Use:{run['acquire_count']:<3} Err:{run['error_count']}"

            # Combine
            row = f"{name_str:<18} {prio_str:<5} {status_str:<10} {health_str:<14} {alloc_str:<22} {stats_str}"
            lines.append(row)

            # Optional: Add error detail line if health is low
            if health_val < 60:
                lines.append(f"   ↳ ⚠️ Low Health Warning. Last Active: {_time_ago(state['last_active_ts'])}")

        lines.append("=" * 80)
        return "\n".join(lines)

    def start_monitoring(self):
        """启用状态观测；按需健康策略不会创建定时探测线程。"""
        if self.monitor_running:
            return

        self.monitor_running = True
        self.monitor_thread = None
        logger.info("AI client monitoring enabled in demand-driven mode (no periodic probes)")

    def stop_monitoring(self):
        """Stop background monitoring."""
        self.monitor_running = False
        self.notify_waiters()

        try:
            self.state_logger.stop()
        except Exception:
            pass

        logger.info("Stopped AI client monitoring")

    def _monitor_loop(self):
        """旧入口保留为空操作；自动探测已由真实业务请求取代。"""
        logger.debug("Periodic AI client monitor loop is disabled")

    def _generate_test_user_name(self, client: BaseAIClient) -> str:
        """生成一个用于显示的测试者名称，包含Client名以防字典Key冲突"""
        # 使用特殊前缀，让前端或日志能一眼看出这是系统行为
        return f"[System Check] {client.name}"

    def _set_test_user(self, client: BaseAIClient):
        """在 user_client_map 中临时注册一个系统测试用户"""
        test_user = self._generate_test_user_name(client)
        with self._lock:
            self.user_client_map[test_user] = {
                "client": client,
                "last_used": time.time()
            }
        logger.debug(f"Assigned test user '{test_user}' to client {client.name}")

    def _clear_test_user(self, client: BaseAIClient):
        """清除该 Client 对应的测试用户"""
        test_user = self._generate_test_user_name(client)
        with self._lock:
            if test_user in self.user_client_map:
                del self.user_client_map[test_user]

    def _check_client_health(self):
        """兼容旧调用：自动检查不再执行网络请求。"""
        logger.debug("Skipped periodic client health check; recovery is demand-driven")
        return 0

    def _cleanup_unavailable_clients(self):
        """
        Remove clients that are marked as UNAVAILABLE (permanently dead).
        Also cleans up user mappings if their held client is removed.
        """
        with self._lock:
            initial_count = len(self.clients)

            # Identify clients to remove
            clients_to_remove = [
                c for c in self.clients
                if c.get_status('status') == ClientStatus.UNAVAILABLE
            ]

            if not clients_to_remove:
                return

            # Remove from main list
            self.clients = [c for c in self.clients if c not in clients_to_remove]

            # Clean up user mappings that refer to removed clients
            users_to_clear = []
            for user, info in self.user_client_map.items():
                if info['client'] in clients_to_remove:
                    users_to_clear.append(user)

            for user in users_to_clear:
                # Note: No need to call _release() as client is dead/unavailable
                del self.user_client_map[user]
                logger.info(f"Removed allocation for user {user} (Client became unavailable)")

            removed = initial_count - len(self.clients)
            if removed > 0:
                logger.info(f"Cleaned up {removed} unavailable clients.")
