# Union Nexus MCP

Ask ChatGPT or Claude about your Union Nexus courses and coursework. The connector exposes 11 read-only tools.

## Set up the ChatGPT student preview

Setup has two parts. The terminal command links your Union Nexus account to the hosted connector. Then you install and connect the plugin in ChatGPT so it can look up your coursework. You sign in to Union once during setup, with no Nexus token to copy.

### Prerequisites

Use a Mac with Node.js 18 or newer, npm, Python 3.10 or newer with `venv` and `pip`, and Chrome or Edge. Sign in to ChatGPT in your regular browser. Your ChatGPT account needs access to **Add custom MCP server**. [ChatGPT custom MCP setup](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)

### 1. Link your Union Nexus account

Open Terminal and run this command, or ask an AI agent to run it for you.

```sh
npx --yes --package=https://union-nexus-mcp-students.vercel.app/nexus-assignments-mcp-0.2.0-student.1.tgz nexus-mcp link
```

1. When Terminal asks you to continue, type `LINK` and press Enter.
2. In the official Union sign-in window, use your Union account and complete MFA. Approve linking your Nexus access when prompted.
3. Wait for Terminal to say **Nexus is linked**. Continue in the regular browser window the launcher opens.

### 2. Install and connect the plugin in ChatGPT

1. In ChatGPT, open **Plugins**, select **+**, then choose **Add custom MCP server**.
2. Enter **Union Nexus Student Preview** as the name. Paste `https://union-nexus-mcp-students.vercel.app/mcp` as the MCP server URL and select **OAuth** for authentication.
3. Review the prompts and save the server. Install the resulting plugin, then select **Connect** if prompted and approve read access. You can use your usual ChatGPT account, even if its email differs from your Union email.

### Test the connection

Open a fresh chat and select **Union Nexus Student Preview**. Ask **“What assignments are due in the next two weeks?”** Once connected, you can use the plugin from ChatGPT with the setup Mac off.

### Reconnect or unlink

If **Connect** asks you to start Nexus setup in Terminal, or your Union access expires, rerun step 1 and finish **Connect** in the browser the launcher opens. If you already installed the preview, use its existing entry in **Plugins**.

To remove the Nexus access stored by the preview, run the same command from step 1 with `unlink` in place of `link` and follow the browser prompts. You can remove the plugin from ChatGPT in **Plugins**.

## Published desktop preview

The desktop preview runs on the computer where you sign in. Install the software listed under Prerequisites, then run:

```sh
npx --yes nexus-assignments-mcp@0.1.0 login
```

Register it with your desktop client. For Codex, run `codex mcp add nexus -- npx --yes nexus-assignments-mcp@0.1.0`. For Claude Code, run `claude mcp add --scope user nexus -- npx --yes nexus-assignments-mcp@0.1.0`.

Run the login command again to reconnect. To remove desktop access, disconnect the local MCP client and delete `~/.config/nexus-mcp/credentials.json`.
