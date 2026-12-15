import os
import atexit
import functools
import time
import json
import inspect
import threading
import contextvars
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import Optional, Callable, Any, Dict, List, Union
import httpx

_active_session_ctx: ContextVar[Optional[Dict[str, Any]]] = ContextVar("_active_session_ctx", default=None)
_DEFAULT_ENGINE_URL = "https://api.limina-ai.tech"

def load_local_limina_config() -> dict:
    for filename in ["limina.yaml", "limina.yml"]:
        if os.path.exists(filename):
            try:
                import yaml
                with open(filename, "r", encoding="utf-8") as f:
                    cfg = yaml.safe_load(f)
                    if isinstance(cfg, dict):
                        return cfg
            except Exception:
                pass
    return {}

def _extract_user_query(args: tuple, kwargs: dict) -> str:
    if args:
        first_arg = args[0]
        if hasattr(first_arg, "__class__") and not isinstance(first_arg, (str, int, float, dict, list, bool)):
            if len(args) > 1:
                return str(args[1])
        else:
            return str(first_arg)
    if kwargs:
        for k in ["query", "user_query", "prompt", "message", "input", "text"]:
            if k in kwargs:
                return str(kwargs[k])
        return str(next(iter(kwargs.values())))
    return "Agent Execution Triggered"

class LiminaThreadPoolExecutor(ThreadPoolExecutor):
    def submit(self, fn: Callable, *args, **kwargs):
        ctx = contextvars.copy_context()
        return super().submit(ctx.run, fn, *args, **kwargs)

class LiminaMonitor:
    """
    Official Python SDK for Limina AI.
    Lightweight, Real-time Trajectory Diagnostics & Regression Testing.
    """
    _instance = None

    def __init__(
        self, 
        api_key: Optional[str] = None,
        profile: Optional[str] = None,
        export_html: bool = False,
        host: Optional[str] = None
    ):
        self.api_key = (api_key or os.getenv("LIMINA_API_KEY") or "").strip()
        if not self.api_key:
            raise ValueError(
                "[limina] API Key is missing. Pass it via LiminaMonitor(api_key='...') "
                "or set the LIMINA_API_KEY environment variable."
            )
        self.config = load_local_limina_config()
        active_prof = profile or self.config.get("strictness_profile") or "standard"
        self.profile = str(active_prof).lower()
        self.export_html = export_html
        self.target_url = (host or _DEFAULT_ENGINE_URL).rstrip("/")
        self._http_client = httpx.Client(timeout=30.0)
        self._executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="limina_trace_uploader")
        self._pending_futures = set()
        self._futures_lock = threading.Lock()
        self._is_closed = False
        LiminaMonitor._instance = self
        atexit.register(self.close)
    @staticmethod
    def wrap_task(fn: Callable) -> Callable:
        ctx = contextvars.copy_context()
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            return ctx.run(fn, *args, **kwargs)
        return wrapper

    @staticmethod
    def propagate_context(fn: Callable) -> Callable:
        return LiminaMonitor.wrap_task(fn)

    def set_profile(self, profile_name: str):
        self.profile = profile_name.lower()
        print(f"[limina] Active evaluation profile set to: [{self.profile}]")

    @classmethod
    def get_instance(cls):
        if not cls._instance:
            raise RuntimeError("[limina] LiminaMonitor is not initialized. Call LiminaMonitor(api_key=...) first.")
        return cls._instance

    def _post(self, endpoint: str, payload: Union[dict, list]) -> dict:
        headers = {
            "Content-Type": "application/json",
            "X-API-Key": self.api_key
        }
        url = f"{self.target_url}{endpoint}"
        try:
            if "/api/" not in endpoint and not endpoint.startswith("/run/"):
                url = f"{self.target_url}/api{endpoint}"
            
            res = self._http_client.post(url, json=payload, headers=headers)
            if res.status_code == 429:
                print(f"[limina] Rate Limit: {res.text}")
                return {"status": "RATE_LIMITED", "error": res.text}
            if res.status_code != 200:
                return {"status": "ERROR", "error": f"HTTP {res.status_code}: {res.text}"}
            
            data = res.json()
            if isinstance(data, str):
                return json.loads(data)
            if isinstance(data, dict) and "data" in data and isinstance(data["data"], list):
                return json.loads(data["data"][0])
            return data
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    def evaluate(self, payload: List[Dict[str, Any]], run_stress_test: bool = False) -> Dict[str, Any]:
        for session in payload:
            if "config" not in session:
                session["config"] = self.config
            if "run_stress_test" not in session:
                session["run_stress_test"] = run_stress_test
        result = self._post("/api/evaluate", payload)

        if "error" in result:
            print(f"[limina] Notice: {result['error']}")
            return result

        if self.export_html and result.get("rendered_html"):
            try:
                with open("report.html", "w", encoding="utf-8") as f:
                    f.write(result["rendered_html"])
                print("[limina] Standalone visual report saved to: report.html")
            except Exception as html_err:
                print(f"[limina] Warning: Could not save report.html: {html_err}")
            
        summary = result.get('executive_summary', {})
        print(f"[limina] Evaluation complete. Health: [{summary.get('health_rating', 'N/A')}] (Success Rate: {summary.get('success_rate_percentage', 0.0):.1f}%)")
        return result

    def evaluate_logs(
        self, 
        input_data: Union[str, List[Dict[str, Any]], Dict[str, Any]], 
        source: str = "auto",
        run_stress_test: bool = False
    ) -> Dict[str, Any]:
        from .adapters import LogAdapter
        trajectories = LogAdapter.auto_convert(input_data, source=source)
        if not trajectories:
            print("[limina] Warning: No valid trajectories extracted from input logs.")
            return {}
        return self.evaluate(trajectories, run_stress_test=run_stress_test)
        
    def compare(
        self, 
        baseline_logs: Union[str, List[Dict[str, Any]], Dict[str, Any]], 
        candidate_logs: Union[str, List[Dict[str, Any]], Dict[str, Any]],
        source: str = "auto",
        fail_on_regression: bool = False
    ) -> Dict[str, Any]:
        from .adapters import LogAdapter
        base_trajectories = LogAdapter.auto_convert(baseline_logs, source=source)
        cand_trajectories = LogAdapter.auto_convert(candidate_logs, source=source)
        
        if not base_trajectories or not cand_trajectories:
            print("[limina] Error: Could not extract valid trajectories for comparison.")
            return {}

        for session in base_trajectories:
            session.setdefault("config", self.config)
        for session in cand_trajectories:
            session.setdefault("config", self.config)

        req_payload = {
            "baseline": base_trajectories,
            "candidate": cand_trajectories,
            "profile": self.profile
        }
        result = self._post("/api/compare", req_payload)
            
        diff = result.get("regression_analysis", {})
        metrics = diff.get("metrics", {})
        verdict = diff.get("verdict", "UNKNOWN")
        ci_status = diff.get("ci_gate_status", "UNKNOWN")
        
        print(f"\n[limina] Regression Verdict: {verdict} (Gate: {ci_status})")
        print("-" * 52)
        print(f"  Δ Accuracy   : {metrics.get('delta_accuracy_percentage', 0.0):+0.1f}%")
        print(f"  Latency      : {metrics.get('baseline_latency_ms', 0.0)}ms -> {metrics.get('candidate_latency_ms', 0.0)}ms")
        print(f"  Fixed        : {diff.get('breakdown', {}).get('fixed_count', 0)} resolved")
        print(f"  Regressions  : {diff.get('breakdown', {}).get('new_regressions_count', 0)} broken")
        print(f"  Action       : {diff.get('recommendation')}")
        print("-" * 52 + "\n")

        if fail_on_regression and ci_status == "BLOCKED":
            reg_count = diff.get('breakdown', {}).get('new_regressions_count', 0)
            raise RuntimeError(f"[limina] CI Gate Blocked: {reg_count} new regression(s) detected. Build blocked.")
        
        return result

    def _send_to_cloud_async(self, payload: List[Dict[str, Any]]):
        if self._is_closed:
            return

        def _worker():
            try:
                self.evaluate(payload)
            except Exception as e:
                print(f"[limina] Background Sync Notice: {e}")

        try:
            future = self._executor.submit(_worker)
            with self._futures_lock:
                self._pending_futures.add(future)
                future.add_done_callback(lambda f: self._pending_futures.discard(f))
        except RuntimeError:
            pass

    def flush(self, timeout: float = 10.0):
        start_time = time.time()
        while time.time() - start_time < timeout:
            with self._futures_lock:
                if not self._pending_futures:
                    return
            time.sleep(0.05)
        print("[limina] Warning: Flush timeout reached before all traces completed uploading.")

    def close(self):
        if self._is_closed:
            return
        self._is_closed = True
        try:
            self.flush(timeout=5.0)
            self._executor.shutdown(wait=True)
            self._http_client.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def trace(self, session_id: str = "default_session", description: str = "Monitored Agent Run", run_stress_test: bool = False):
        def decorator(func: Callable):
            if inspect.iscoroutinefunction(func):
                @functools.wraps(func)
                async def async_wrapper(*args, **kwargs):
                    start_time = time.time()
                    user_text = _extract_user_query(args, kwargs)
                    ctx = {
                        "nodes": [{"id": "n1", "type": "user", "text": user_text}],
                        "edges": [],
                        "last_node_id": "n1",
                        "node_counter": 2,
                        "lock": threading.Lock()
                    }
                    token = _active_session_ctx.set(ctx)
                    output_text = "EXECUTION_INTERRUPTED"
                    try:
                        result = await func(*args, **kwargs)
                        output_text = str(result)
                        return result
                    except Exception as e:
                        output_text = f"EXECUTION_ERROR: {str(e)}"
                        raise e
                    finally:
                        duration_ms = (time.time() - start_time) * 1000.0
                        active_ctx = _active_session_ctx.get()
                        if active_ctx:
                            with active_ctx["lock"]:
                                agent_node_id = f"n{active_ctx['node_counter']}"
                                active_ctx["nodes"].append({
                                    "id": agent_node_id,
                                    "type": "agent",
                                    "text": output_text,
                                    "execution_time_ms": round(duration_ms, 2)
                                })
                                active_ctx["edges"].append({
                                    "from": active_ctx["last_node_id"],
                                    "to": agent_node_id
                                })
                                payload = [{
                                    "session_id": session_id,
                                    "description": description,
                                    "nodes": active_ctx["nodes"],
                                    "edges": active_ctx["edges"],
                                    "run_stress_test": run_stress_test,
                                    "config": self.config
                                }]
                            self._send_to_cloud_async(payload)
                        _active_session_ctx.reset(token)

                return async_wrapper
            else:
                @functools.wraps(func)
                def sync_wrapper(*args, **kwargs):
                    start_time = time.time()
                    user_text = _extract_user_query(args, kwargs)
                    ctx = {
                        "nodes": [{"id": "n1", "type": "user", "text": user_text}],
                        "edges": [],
                        "last_node_id": "n1",
                        "node_counter": 2,
                        "lock": threading.Lock()
                    }
                    token = _active_session_ctx.set(ctx)
                    output_text = "EXECUTION_INTERRUPTED"
                    try:
                        result = func(*args, **kwargs)
                        output_text = str(result)
                        return result
                    except Exception as e:
                        output_text = f"EXECUTION_ERROR: {str(e)}"
                        raise e
                    finally:
                        duration_ms = (time.time() - start_time) * 1000.0
                        active_ctx = _active_session_ctx.get()
                        if active_ctx:
                            with active_ctx["lock"]:
                                agent_node_id = f"n{active_ctx['node_counter']}"
                                active_ctx["nodes"].append({
                                    "id": agent_node_id,
                                    "type": "agent",
                                    "text": output_text,
                                    "execution_time_ms": round(duration_ms, 2)
                                })
                                active_ctx["edges"].append({
                                    "from": active_ctx["last_node_id"],
                                    "to": agent_node_id
                                })
                                payload = [{
                                    "session_id": session_id,
                                    "description": description,
                                    "nodes": active_ctx["nodes"],
                                    "edges": active_ctx["edges"],
                                    "run_stress_test": run_stress_test,
                                    "config": self.config
                                }]
                            self._send_to_cloud_async(payload)
                        _active_session_ctx.reset(token)

                return sync_wrapper

        return decorator

    def trace_tool(self, tool_name: str = "custom_tool"):
        def decorator(func: Callable):
            def _format_tool_output(result: Any, error_msg: Optional[str]) -> str:
                if error_msg is not None:
                    return f"TOOL_ERROR: {error_msg}"
                if result is None:
                    return json.dumps({"status": "success", "result": None})
                if isinstance(result, (dict, list)):
                    return json.dumps(result)
                return str(result)

            if inspect.iscoroutinefunction(func):
                @functools.wraps(func)
                async def async_tool_wrapper(*args, **kwargs):
                    start_time = time.time()
                    result = None
                    error_msg = None
                    try:
                        result = await func(*args, **kwargs)
                        return result
                    except Exception as e:
                        error_msg = str(e)
                        raise e
                    finally:
                        duration_ms = (time.time() - start_time) * 1000.0
                        active_ctx = _active_session_ctx.get()
                        if active_ctx:
                            with active_ctx["lock"]:
                                tool_node_id = f"n{active_ctx['node_counter']}"
                                active_ctx["node_counter"] += 1
                                tool_text = _format_tool_output(result, error_msg)

                                active_ctx["nodes"].append({
                                    "id": tool_node_id,
                                    "type": "tool",
                                    "name": tool_name,
                                    "text": tool_text,
                                    "execution_time_ms": round(duration_ms, 2)
                                })
                                active_ctx["edges"].append({
                                    "from": active_ctx["last_node_id"],
                                    "to": tool_node_id
                                })
                                active_ctx["last_node_id"] = tool_node_id

                return async_tool_wrapper
            else:
                @functools.wraps(func)
                def sync_tool_wrapper(*args, **kwargs):
                    start_time = time.time()
                    result = None
                    error_msg = None
                    try:
                        result = func(*args, **kwargs)
                        return result
                    except Exception as e:
                        error_msg = str(e)
                        raise e
                    finally:
                        duration_ms = (time.time() - start_time) * 1000.0
                        active_ctx = _active_session_ctx.get()
                        if active_ctx:
                            with active_ctx["lock"]:
                                tool_node_id = f"n{active_ctx['node_counter']}"
                                active_ctx["node_counter"] += 1
                                tool_text = _format_tool_output(result, error_msg)

                                active_ctx["nodes"].append({
                                    "id": tool_node_id,
                                    "type": "tool",
                                    "name": tool_name,
                                    "text": tool_text,
                                    "execution_time_ms": round(duration_ms, 2)
                                })
                                active_ctx["edges"].append({
                                    "from": active_ctx["last_node_id"],
                                    "to": tool_node_id
                                })
                                active_ctx["last_node_id"] = tool_node_id

                return sync_tool_wrapper

        return decorator