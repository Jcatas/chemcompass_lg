"""ChemCompass agent layer: LangChain tools + LangGraph workflow over the compute core.

The compute core (``chemcompass/core/code``) is imported never, executed always:
every stage call goes through the module CLI shipped in the release, and every
completion decision comes from the release's own deterministic validator.
"""
__version__ = "0.1.0"
