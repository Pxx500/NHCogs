const scenario = document.querySelector("#scenario");
const panes = ["previous", "proposed"].map((id) => ({
  input: document.getElementById(id),
  file: document.getElementById(id + "-file"),
  error: document.getElementById(id + "-error"),
  output: document.getElementById(id + "-output"),
}));

function readPane(pane) {
  pane.error.textContent = "";
  pane.output.replaceChildren();
  if (!pane.input.value.trim()) return {};
  try {
    const data = JSON.parse(pane.input.value);
    if (data && Object.hasOwn(data, "events")) {
      if (
        !data.events ||
        typeof data.events !== "object" ||
        Array.isArray(data.events)
      ) {
        throw Error("events must map scenario names to messages.");
      }
      return { events: data.events };
    }
    return { messages: data };
  } catch (error) {
    pane.error.textContent = error.message;
    return {};
  }
}

function render() {
  const captures = panes.map(readPane);
  const names = [
    ...new Set(
      captures.flatMap((capture) => Object.keys(capture.events || {})),
    ),
  ];
  const selected = names.includes(scenario.value) ? scenario.value : names[0];
  scenario.replaceChildren(...names.map((name) => new Option(name, name)));
  if (selected !== undefined) scenario.value = selected;
  document.getElementById("scenario-picker").hidden = !names.length;
  for (const [index, capture] of captures.entries()) {
    const pane = panes[index];
    if (capture.events && !Object.hasOwn(capture.events, selected)) {
      pane.output.textContent = "Scenario absent from this capture";
      continue;
    }
    const value = capture.events ? capture.events[selected] : capture.messages;
    if (value === undefined) continue;
    const messages = Array.isArray(value) ? value : [value];
    try {
      if (messages.length)
        pane.output.innerHTML = messages.map(DiscordPreview.message).join("");
      else pane.output.textContent = "No messages sent";
    } catch (error) {
      pane.error.textContent = error.message;
    }
  }
}

for (const pane of panes) {
  pane.input.addEventListener("input", render);
  pane.file.addEventListener("change", async () => {
    const file = pane.file.files[0];
    if (!file) return;
    try {
      pane.input.value = await file.text();
      render();
    } catch (error) {
      pane.error.textContent = error.message;
    }
  });
}
scenario.addEventListener("change", render);
document.getElementById("narrow").addEventListener("change", (event) => {
  document.body.classList.toggle("narrow", event.target.checked);
});
render();
