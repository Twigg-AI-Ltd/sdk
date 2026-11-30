# Answer the last prompt again, then replace the prompt. Both delete what they replace.
from twigg import Twigg

twigg = Twigg(model="gpt-6-luna")
chat = twigg.chats.open(namespace="examples")

print(chat.send("Suggest a name for a cat.").text)

prompt = chat.last_prompt()
assert prompt is not None
print(chat.regenerate(prompt.id).final().text)
print(chat.edit(prompt.id, "Suggest a name for a dog.").final().text)

for part in chat.history(after_ordinal=-1):
    print(part.role, part.part.type, getattr(part.part, "text", ""))
chat.delete()
