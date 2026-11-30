// Answer the last prompt again, then replace the prompt. Both delete what they replace.
import { Twigg } from "@twigg/sdk";

const twigg = new Twigg({ model: "gpt-6-luna" });
const chat = await twigg.chats.open({ namespace: "examples" });

console.log((await chat.send("Suggest a name for a cat.")).text);

const prompt = await chat.lastPrompt();
console.log((await chat.regenerate(prompt.id).final()).text);
console.log((await chat.edit(prompt.id, "Suggest a name for a dog.").final()).text);

for await (const part of chat.history({ after_ordinal: -1 }))
  console.log(part.role, part.part.type, part.part.text ?? "");
await chat.delete();
