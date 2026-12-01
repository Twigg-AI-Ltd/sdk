// Ask before a tool runs. With `needsApproval`, the loop stops before running anything in that
// step and lists the calls on `approvalRequests`. Decide, then resume with `approvals`: approved
// calls run with the arguments the model sent, denied ones go back to the model as an error.
import { Twigg, tool } from "@twigg/sdk";

const deleteFile = tool({
  name: "delete_file",
  description: "Delete a file",
  inputSchema: { type: "object", properties: { path: { type: "string" } }, required: ["path"] },
  needsApproval: true, // or a function of the input, such as ({ path }) => path.startsWith("/etc")
  run: ({ path }) => `deleted ${path}`,
});

const twigg = new Twigg({ model: "gpt-6-luna" });
const chat = await twigg.chats.open({ namespace: "examples", title: "Approvals example" });

const first = await chat.runTools("Delete notes.txt, please.", { tools: [deleteFile] }).final();
console.log("stop reason:", first.stopReason); // awaiting_approval

// In an app this is where the user clicks Approve or Deny, possibly much later.
const approvals = first.approvalRequests.map((call) => {
  console.log(`  asks to run ${call.name}(${JSON.stringify(call.input)})`);
  return { toolUseId: call.id, approved: true };
});

// Nothing new to say: the resumed loop answers the pending calls and carries on.
const second = await chat.runTools([], { tools: [deleteFile], approvals }).final();
console.log(second.result.text);
