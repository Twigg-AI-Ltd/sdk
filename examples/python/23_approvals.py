# Ask before a tool runs. With `needs_approval`, the loop stops before running anything in that
# step and lists the calls on `approval_requests`. Decide, then resume with `approvals`: approved
# calls run with the arguments the model sent, denied ones go back to the model as an error.
from twigg import ToolApproval, Twigg, tool


@tool(needs_approval=True)  # or a function of the input and context
def delete_file(path: str) -> str:
    """Delete a file."""
    return f"deleted {path}"


twigg = Twigg(model="gpt-6-luna")
chat = twigg.chats.open(namespace="examples", title="Approvals example")

first = chat.run_tools("Delete notes.txt, please.", tools=[delete_file]).final()
print("stop reason:", first.stop_reason)  # awaiting_approval

# In an app this is where the user clicks Approve or Deny, possibly much later.
approvals: list[ToolApproval] = []
for call in first.approval_requests:
    print(f"  asks to run {call.name}({call.input})")
    approvals.append(ToolApproval(call.id, approved=True))

# Nothing new to say: the resumed loop answers the pending calls and carries on.
second = chat.run_tools([], tools=[delete_file], approvals=approvals).final()
print(second.result.text)
