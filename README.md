# Union Nexus MCP

Ask ChatGPT or Claude about your Union Nexus courses and coursework. The connector exposes 11 read-only tools.

## Hosted setup

The hosted connector is in a private pilot. npm currently publishes the desktop preview. See [release status](RELEASE.md) for availability.

### Prerequisites

Use a computer with Node.js 18 or newer, npm, Python 3.10 or newer with `venv` and `pip`, and Chrome or Edge. Use your own Union Nexus account and a ChatGPT or Claude account that supports custom connectors.

### Connect

When hosted setup is released, run this command or ask an AI agent to start it for you.

```sh
npx nexus-assignments-mcp@latest link
```

Complete your Union sign-in and MFA once, and approve storing Nexus access. The launcher opens ChatGPT and Claude in the same setup browser. In each platform you want to use, add **Union Nexus** with OAuth and approve access once. Both platforms use `https://union-nexus-mcp.vercel.app/mcp`. [ChatGPT setup](https://developers.openai.com/api/docs/guides/custom-mcp-server) · [Claude setup](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)

Open a fresh chat, select Union Nexus, and ask **“List my Nexus courses and the assignments due in the next two weeks.”**

### Reconnect or unlink

Run `npx nexus-assignments-mcp@latest link` again if you need to connect from a new browser or if Nexus access expires or is revoked. Complete Union sign-in in the setup browser. Run `npx nexus-assignments-mcp@latest unlink` to remove the hosted credential and stop Nexus access from both platforms. You can remove either connector in that platform's settings.

## Published desktop preview

The desktop preview runs on the computer where you sign in. Use the prerequisites above, then run:

```sh
npx --yes nexus-assignments-mcp@0.1.0 login
```

Register it with your desktop client. For Codex, run `codex mcp add nexus -- npx --yes nexus-assignments-mcp@0.1.0`. For Claude Code, run `claude mcp add --scope user nexus -- npx --yes nexus-assignments-mcp@0.1.0`.

Run the login command again to reconnect. To remove desktop access, disconnect the local MCP client and delete `~/.config/nexus-mcp/credentials.json`.
