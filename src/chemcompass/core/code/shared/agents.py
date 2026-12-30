# shim: mock the agents module for function_tool decorator
import types
_agents_mod = types.ModuleType("agents")
_agents_mod.function_tool = lambda f: f
import sys as _sys
_sys.modules["agents"] = _agents_mod
