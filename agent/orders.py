import json

from server.errors import ServiceError


def message(role, content):
    return {"role": role, "content": content}


def object_answer(text):
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ServiceError(502, "agent_invalid_output", "Model did not return a JSON object")
    return value


async def run(task, orders, infer):
    plan, first_tokens = await infer([
        message("system", 'Plan a single tool call for the task. Return only JSON with the shape '
                          '{"name":"lookup_order","arguments":{"order_id":"..."}}. Copy the exact order ID.'),
        message("user", task),
    ], 128)
    action = object_answer(plan)
    args = action.get("arguments")
    if (action.get("name") != "lookup_order" or not isinstance(args, dict) or
            set(args) != {"order_id"} or not isinstance(args["order_id"], str)):
        raise ServiceError(502, "agent_invalid_tool", "Model did not select an allowed tool with valid arguments")
    order_id = args["order_id"]
    facts = orders.get(order_id)
    if facts is None:
        raise ServiceError(422, "order_not_found", "Order was not present in request tool data")
    answer, second_tokens = await infer([
        message("system", "Answer the task using the lookup result supplied below. Return a JSON object "
                          "with order_id, status, and eta_days. Preserve the values and types."),
        message("user", json.dumps({"task": task, "lookup_order_result": {"order_id": order_id, **facts}}, ensure_ascii=False)),
    ], 192)
    return {"answer": object_answer(answer), "tool_calls": [{"name": "lookup_order", "arguments": args}],
            "usage": {"model_calls": 2, "completion_tokens": first_tokens + second_tokens}}
