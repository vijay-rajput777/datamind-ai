"""LangGraph workflow.

    planner -> database -> sql <-> execute -> respond                       (database)
            -> schema_answer                                                (schema)
            -> document -> rag                                              (document)
            -> database -> sql <-> execute -> document -> rag               (hybrid)
            -> decline                                                      (clarify / unsupported)
"""

from functools import partial

from langgraph.graph import END, START, StateGraph

from app.ai.agents.common import AgentDeps, AnalysisState
from app.ai.agents.database import database_node
from app.ai.agents.planner import planner_node
from app.ai.agents.rag import grounded_answer_node, retrieve_node
from app.ai.agents.response import decline_node, response_node, schema_answer_node
from app.ai.agents.sql import execute_node, generate_node


def route_after_plan(state: AnalysisState) -> str:
    return state.get("route", "unsupported")


def route_after_execute(state: AnalysisState) -> str:
    if state.get("last_error"):
        return "retry"
    return "hybrid" if state.get("route") == "hybrid" else "ok"


def build_analysis_graph(deps: AgentDeps):
    g = StateGraph(AnalysisState)
    g.add_node("planner", partial(planner_node, deps=deps))
    g.add_node("database", partial(database_node, deps=deps))
    g.add_node("sql", partial(generate_node, deps=deps))
    g.add_node("execute", partial(execute_node, deps=deps))
    g.add_node("respond", partial(response_node, deps=deps))
    g.add_node("schema_answer", partial(schema_answer_node, deps=deps))
    g.add_node("document", partial(retrieve_node, deps=deps))
    g.add_node("rag", partial(grounded_answer_node, deps=deps))
    g.add_node("decline", partial(decline_node, deps=deps))

    g.add_edge(START, "planner")
    g.add_conditional_edges(
        "planner",
        route_after_plan,
        {
            "database": "database", "hybrid": "database", "schema": "schema_answer", "document": "document",
            "clarify": "decline", "unsupported": "decline",
        },
    )
    g.add_edge("database", "sql")
    g.add_edge("sql", "execute")
    g.add_conditional_edges("execute", route_after_execute, {"retry": "sql", "ok": "respond", "hybrid": "document"})
    g.add_edge("document", "rag")
    g.add_edge("respond", END)
    g.add_edge("rag", END)
    g.add_edge("schema_answer", END)
    g.add_edge("decline", END)
    return g.compile()
