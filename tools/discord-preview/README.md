# Discord message preview

Open `index.html` directly from this directory. The page works offline with its adjacent JavaScript and CSS files. Both panes start with a synthetic role update.

## Review a change

1. Run the same synthetic command or listener case against the previous and proposed versions of the cog. Intercept its final send. For example, in a test with a mocked `ctx.send`, capture the text argument and call `to_dict()` on each `discord.Embed`. Keep assertions about the destination, permissions, allowed mentions and send count in the cog test.
2. Paste the captured messages into **Previous** and **Proposed**, or load a JSON file in each pane. The preview updates as you type. Select **Narrow width** to check field wrapping.
3. For several cases, save both runs as capture sets with the same scenario names. Choose a scenario in the page to compare it. For automated checks, run the comparator from the repository root:

```sh
python tools/discord-preview/compare.py previous.json proposed.json
```

The comparator prints a unified JSON diff for each added, removed or changed scenario. It exits with status 0 for identical captures and 1 for differences. Field order, inline layout and send order all count. Use deterministic inputs, including a fixed timestamp when the cog displays the current time.

## Inputs

Each pane accepts a Discord message object with `content` or `embeds`, a single rich embed, an ordered array of messages, or a capture set. The CLI takes capture sets. This example includes a case where the listener sends nothing:

```json
{
  "events": {
    "role_added": {
      "embeds": [{
        "title": "Role added",
        "fields": [
          {"name": "Member", "value": "Mira", "inline": true},
          {"name": "Role", "value": "Workshop member", "inline": true}
        ]
      }]
    },
    "ignored_member": []
  }
}
```

The renderer approximates Discord's dark message view, including common Markdown, inline fields, color, author, thumbnail, image and footer. Mentions show their IDs, and the sender and send time are illustrative. External media uses placeholders. Interactive components, attachments, exact client typography and API validation are outside its scope.

## Tests

From the repository root:

```sh
node --test tools/discord-preview/renderer.test.cjs
python -m unittest discover -s tools/discord-preview -p "test_*.py"
```
