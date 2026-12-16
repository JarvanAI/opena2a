import path from 'node:path';
import { cliCommandPrefix, PACKAGE_ROOT } from '../../runtime/targets/package-bin.mjs';
import { TARGET_EFFORTS, TARGET_MODEL_SHORTCUTS } from '../../runtime/targets/config.mjs';
import { listActiveTargetIds } from '../../runtime/drivers/index.mjs';

export const SIDECAR_SERVER_PATH = path.join(
  PACKAGE_ROOT,
  'src',
  'hosts',
  'sidebar',
  'sidecar-server.mjs'
);

export const MOUNTABLE_TARGET_IDS = listActiveTargetIds();

const TARGET_DOCS = {
  codex: {
    title: 'OpenAI Codex (`codex`)',
    defaultNote:
      '`~/.cospan/config.json` and `<workspace>/.cospan/config.json` defaults; ' +
      'pass `inherit` to defer to Codex CLI settings',
    strengths:
      'Delegate code review, second-opinion debugging, repository research, ' +
      'scoped implementation tasks, or (only when explicitly requested via Codex) ' +
      'raster image generation/editing to OpenAI Codex CLI.',
  },
  agy: {
    title: 'Google Antigravity (`agy`)',
    defaultNote: '`~/.cospan/config.json` and `<workspace>/.cospan/config.json` defaults',
    strengths:
      'Delegate repository-wide research, multimodal/large-context analysis, code review, ' +
      'or implementation tasks to Google Antigravity CLI.',
  },
  claude: {
    title: 'Anthropic Claude Code (`claude`)',
    defaultNote:
      '`~/.cospan/config.json` and `<workspace>/.cospan/config.json` defaults; ' +
      'pass `inherit` to use Claude Code settings default',
    strengths:
      'Delegate code review, architectural analysis, repository debugging, ' +
      'or scoped implementation tasks to Anthropic Claude Code CLI.',
  },
  dsh: {
    title: 'DeepSeek Harness (`dsh`)',
    defaultNote:
      'defaults to `inherit` so `dsh --profile headless` uses your configured ' +
      'DeepSeek Harness provider/model without overriding `~/.dsh`',
    strengths:
      'Delegate repository research, verification, second-opinion debugging, ' +
      'or implementation tasks to DeepSeek Harness CLI.',
  },
  grok: {
    title: 'xAI Grok Build (`grok`)',
    defaultNote:
      'defaults to `inherit` so `grok -p` uses your configured ' +
      'Grok Build model without overriding `~/.grok`',
    strengths:
      'Delegate repository research, fast code review, real-time web/X research and ' +
      'verification, second-opinion debugging, or scoped implementation tasks to Grok Build CLI.',
  },
};

function renderAgyTargetExtraSection(targetId) {
  if (targetId === 'codex') {
    return (
      `\n## 4. Raster Image Generation & Editing (Explicit Opt-In)\n\n` +
      `- **Only when the user explicitly asks to generate or edit an image via Codex / ` +
      `\`cospan-codex\`** (never hijack generic image requests meant for the host's default ` +
      `image tools): read \`references/draw.md\` (in this skill's directory) before ` +
      `dispatching.\n` +
      `- Covers built-in \`$imagegen\` (\`image_gen\` on ChatGPT subscription, no ` +
      `\`OPENAI_API_KEY\`), \`--effort low\` writable dispatch, transparent alpha output, ` +
      `and multi-turn visual edits via \`continue\`.\n`
    );
  }
  if (targetId === 'grok') {
    return (
      `\n## 4. Real-Time Web & X Research (Native Capability)\n\n` +
      `- Read \`references/live-search.md\` (in this skill's directory) before dispatching ` +
      `live web/X research (\`web_search\`, \`web_fetch\`, \`open_page\`, ` +
      `\`x_keyword_search\`, \`x_semantic_search\`, \`x_user_search\`, \`x_thread_fetch\`).\n`
    );
  }
  return '';
}

function renderCodexTargetExtraSection(targetId) {
  if (targetId === 'codex') {
    return (
      `\n## 3. Raster Image Generation & Editing (Non-Codex Hosts, Explicit Opt-In)\n\n` +
      `- **Only when running in a non-Codex host (such as Claude Code or DeepSeek Harness) ` +
      `and the user explicitly asks to generate or edit an image via Codex**: read ` +
      `\`<skill-dir>/references/draw.md\` (\`references/draw.md\` in this skill's directory) ` +
      `before dispatching. Inside Codex itself, use \`$imagegen\` directly instead of ` +
      `delegating.\n`
    );
  }
  if (targetId === 'grok') {
    return (
      `\n## 3. Real-Time Web & X Research (Native Capability)\n\n` +
      `- Read \`<skill-dir>/references/live-search.md\` (\`references/live-search.md\` in this ` +
      `skill's directory) before dispatching live web/X research.\n`
    );
  }
  return '';
}

function formatTargetModelShortcuts(targetId) {
  return (TARGET_MODEL_SHORTCUTS[targetId] || []).map((s) => `\`${s}\``).join(', ');
}

function formatTargetEffortsNote(targetId) {
  const { values, qualifier } = TARGET_EFFORTS[targetId];
  const list = values.map((v) => `\`${v}\``).join(', ');
  return qualifier
    ? `supported \`--effort\`: ${list} (${qualifier})`
    : `supported \`--effort\`: ${list}`;
}

function formatModelsContractNote(targetId, doc) {
  const shortcuts = formatTargetModelShortcuts(targetId);
  const effortsNote = formatTargetEffortsNote(targetId);
  return (
    `**Models & effort (verbatim shortcut contract)**: pass user model shortcuts ` +
    `**verbatim** to \`model\` / \`--model\` (${shortcuts}), pass explicit full model IDs ` +
    `or \`<provider>/<model>\` verbatim when specified, or omit \`model\` / \`--model\` ` +
    `when unspecified so \`cospan\` uses effective target defaults (${doc.defaultNote}). ` +
    `**Never guess or expand version numbers (such as \`gpt-6.0-*\`) or append effort ` +
    `suffixes (such as \`-medium\`) on the host side**—always pass reasoning effort ` +
    `separately via \`effort\` / \`--effort\` (${effortsNote}) and let \`cospan\` ` +
    `resolve shortcuts deterministically at runtime.`
  );
}

function renderAgyWaitRecipeSection(cmd, useInlineWait) {
  if (useInlineWait) {
    return (
      `## 2. Antigravity (\`agy\`) Zero-Polling Wait Recipe (Windows Single-Command)\n\n` +
      `Collect delegations using Antigravity's native background task wakeup—**never poll in a ` +
      `loop**:\n\n` +
      `1. Run \`send --wait\` (or \`continue --wait\`) via \`run_command\` with ` +
      `\`WaitMsBeforeAsync: 500\`. It prints \`[cospan] job <id> started\` to stderr ` +
      `immediately, keeps the worker alive inside the Windows Job Object, and exits directly ` +
      `with the full report once settled.\n` +
      `   - **Never split \`send\` and \`wait\` across separate \`run_command\` calls on ` +
      `Windows** (Antigravity closes each command's Job Object on exit and kills detached ` +
      `workers). For parallel tasks, launch multiple \`send --wait\` \`run_command\` calls in ` +
      `the same turn.\n` +
      `2. **End your turn (call no more tools)** unless you have genuinely independent local ` +
      `work to do first. Antigravity will automatically wake you as soon as the command exits ` +
      `with the deliverable output!\n` +
      `3. Exit codes of \`--wait\` / \`wait\`: \`0\` = done (stdout has the full report), \`2\` ` +
      `= still running (re-run \`wait <job-id>\`), \`3\` = error, \`4\` = canceled, \`5\` = ` +
      `timed out with a resumable session (ask the user before continuing).\n\n`
    );
  }
  return (
    `## 2. Antigravity (\`agy\`) Zero-Polling Wait Recipe\n\n` +
    `After \`send\` prints \`Job <id> started\`, collect it using Antigravity's native ` +
    `background task wakeup—**never poll in a loop**:\n\n` +
    `1. Run \`send\` with \`run_command\` (\`WaitMsBeforeAsync: 5000\`) ` +
    `to capture \`<job-id>\`.\n` +
    `2. Immediately launch \`wait\` with \`WaitMsBeforeAsync: 500\` so Antigravity backgrounds ` +
    `the wait task:\n` +
    `   \`\`\`bash\n` +
    `   ${cmd} wait <job-id> --timeout 30m\n` +
    `   # Or batch WaitAll across multiple parallel jobs (allSettled barrier):\n` +
    `   ${cmd} wait <id1> <id2> --timeout 30m\n` +
    `   \`\`\`\n` +
    `   - **Batch vs. separate \`wait\`:**\n` +
    `     - **Batch (\`wait id1 id2 ...\`):** use when the next step needs all parallel ` +
    `outputs together (e.g., merging multi-module reviews or validating parallel subtasks ` +
    `together)—wakes the host only once.\n` +
    `     - **Separate (\`wait id1\` & \`wait id2\`):** use when parallel jobs are independent ` +
    `with uneven runtimes (e.g., 2 min vs. 15 min) and you want to act on whichever finishes ` +
    `first.\n` +
    `   - **Single-command option (\`--wait\`):** Pass \`--wait\` on \`send\` / \`continue\` / ` +
    `\`restart\` (with \`WaitMsBeforeAsync: 500\`) to submit and wait in one call—especially ` +
    `useful in process-reaping sandboxes where detached workers cannot outlive a command.\n` +
    `3. **End your turn (call no more tools)** unless you have genuinely independent local ` +
    `work to do first. Antigravity will automatically wake you as soon as \`wait\` exits with ` +
    `the deliverable output!\n` +
    `4. Exit codes of \`wait\` / \`--wait\`: \`0\` = done (stdout has the full report), \`2\` ` +
    `= still running (launch \`wait\` again; batch timeout emits bounded <= 8 KiB status JSON ` +
    `without duplicating completed bodies), \`3\` = error, \`4\` = canceled, \`5\` = timed out ` +
    `with a resumable session (ask the user before continuing).\n\n`
  );
}

function renderAgyLaunchAndWaitSections(targetId, cmd, doc, useInlineWait) {
  const waitFlag = useInlineWait ? ' --wait' : '';
  const effortOptions = TARGET_EFFORTS[targetId].values.join('|');
  const launchTitle = useInlineWait
    ? 'Managed delegation (`send --wait`, default for any real task or tool-using work)'
    : 'Background session (`send`, default for any real task or tool-using work)';
  return (
    `## 1. Launch (\`send${waitFlag}\` vs \`ask\`)\n\n` +
    `- **${launchTitle}:**\n` +
    `  \`\`\`bash\n` +
    `  ${cmd} send --to ${targetId}${waitFlag} [--readonly] [--restricted] [--raw] \\\n` +
    `    [--model <id>] [--effort <${effortOptions}>] [--timeout 60m] --prompt "<task>"\n` +
    `  \`\`\`\n` +
    `  - **Permissions**: Runs \`unrestricted\` by default so cross-directory reads, builds, ` +
    `and tool caches never stall on OS sandbox prompts. Pass \`--restricted\` (or set ` +
    `\`"permissions": "restricted"\` in \`config.json\`) only when OS sandboxing is explicitly ` +
    `desired.\n` +
    `  - Add \`--readonly\` for research, review, or verification where ${targetId} must NOT ` +
    `modify workspace files.\n` +
    `  - Omit \`--readonly\` when ${targetId} should edit files in the current workspace ` +
    `(pre-existing dirty paths are automatically listed in the envelope, and post-run file ` +
    `deltas are appended to the result).\n` +
    `  - Add \`--raw\` only when passing a pre-framed machine protocol prompt with zero ` +
    `envelope wrapping.\n` +
    `  - For multi-paragraph prompts, write to a scratch file and pass \`--prompt-file <path>\` ` +
    `(or pipe via \`--stdin\`).\n` +
    `  - ${formatModelsContractNote(targetId, doc)}\n\n` +
    `- **Fast zero-tool foreground check (\`ask\`, seconds-long factual Q&A only):**\n` +
    `  \`\`\`bash\n` +
    `  ${cmd} ask --to ${targetId} --prompt "<short question>"\n` +
    `  \`\`\`\n\n` +
    renderAgyWaitRecipeSection(cmd, useInlineWait)
  );
}

export function renderAgyHostTargetSkill({ targetId, cospanBin, platform = process.platform }) {
  const doc = TARGET_DOCS[targetId];
  const cmd = cliCommandPrefix(cospanBin);
  const useInlineWait = platform === 'win32';
  const waitFlag = useInlineWait ? ' --wait' : '';
  const selfNote =
    targetId === 'agy'
      ? ' Use when you need explicit `--model` or `--effort` selection not exposed by ' +
        'built-in subagents, or a detached cospan session.'
      : '';
  const desc =
    `Point-to-point headless delegation to ${doc.title} via cospan. ` +
    `${doc.strengths} Model shortcuts include ${formatTargetModelShortcuts(targetId)}.${selfNote}`;
  const extraSection = renderAgyTargetExtraSection(targetId);
  const continueNote = useInlineWait
    ? `(Run with \`WaitMsBeforeAsync: 500\` and end your turn; send only the delta instruction ` +
      `rather than restating the whole prior prompt.)\n`
    : `(Send only the delta instruction rather than restating the whole prior prompt; ` +
      `collect the new linked job ID with \`wait\`, or pass \`--wait\` to wait in one call.)\n`;
  return (
    `---\nname: cospan-${targetId}\ndescription: ${desc}\n---\n\n` +
    `# cospan-${targetId} — Delegate to ${doc.title}\n\n` +
    `\`cospan-${targetId}\` is a **persona-free** point-to-point delegation primitive. Do not ` +
    `rely on hidden role personas—state what you want inspected, reviewed, or changed directly ` +
    `in \`--prompt\`, and choose workspace write intent explicitly (\`--readonly\` vs default ` +
    `writable).\n\n` +
    renderAgyLaunchAndWaitSections(targetId, cmd, doc, useInlineWait) +
    `## 3. Multi-Turn Continuation & Result Discipline\n\n` +
    `- **Follow up in the exact same ${targetId} session:**\n` +
    `  \`\`\`bash\n` +
    `  ${cmd} continue --id <job-id>${waitFlag} --prompt "<delta follow-up instructions>"\n` +
    `  # or resume the latest finished ${targetId} job in this workspace:\n` +
    `  ${cmd} continue --last --to ${targetId}${waitFlag} ` +
    `--prompt "<delta follow-up instructions>"\n` +
    `  \`\`\`\n` +
    `  ${continueNote}` +
    `- **Bounded progress peek (<= 8 KiB JSON with \`phase\` & \`touched_files\`, ` +
    `only if the user asks mid-flight):**\n` +
    `  \`\`\`bash\n` +
    `  ${cmd} observe <job-id>\n` +
    `  \`\`\`\n` +
    `- **Cancel a running job:** \`${cmd} cancel <job-id>\`\n` +
    `- **Result handling & evidence boundaries:**\n` +
    `  - Preserve ${targetId}'s \`file:line\` citations, observed facts vs hypotheses, ` +
    `and severity ordering accurately.\n` +
    `  - Never mask a failed or timed-out delegation with a silent host-side substitute—report ` +
    `the delegation failure first.\n` +
    `  - When \`--readonly\` was used for a review, present the findings to the user before ` +
    `auto-applying controversial edits if they only asked for a review.\n` +
    extraSection
  );
}

export function renderAgyHostJobsSkill({ cospanBin, platform = process.platform }) {
  const cmd = cliCommandPrefix(cospanBin);
  const useInlineWait = platform === 'win32';
  const desc =
    'Internal job collection and lifecycle protocol for cospan background jobs in Antigravity.';
  const waitLines = useInlineWait
    ? `- \`${cmd} send --to <target> --wait ...\` / \`continue ... --wait\` / ` +
      `\`restart <id> --wait\` — required single-command path on Windows (\`WaitMsBeforeAsync: ` +
      `500\`); keeps the worker alive inside the Windows Job Object and wakes Antigravity ` +
      `directly on completion.\n` +
      `- \`${cmd} wait <id...> --timeout 30m\` — collect an already-running job inside the same ` +
      `execution context.\n`
    : `- \`${cmd} wait <id...> --timeout 30m\` — run via \`run_command\` with ` +
      `\`WaitMsBeforeAsync: 500\` and stop calling tools so Antigravity wakes you on completion ` +
      `(pass multiple IDs for a pure WaitAll barrier when all parallel outputs are needed ` +
      `together; use separate \`wait\` calls when runtimes are uneven and you want to act on ` +
      `whichever finishes first).\n` +
      `- \`${cmd} send --to <target> --wait ...\` / \`continue ... --wait\` / ` +
      `\`restart <id> --wait\` — single-command submit-and-wait (\`WaitMsBeforeAsync: 500\`), ` +
      `useful in process-reaping sandboxes where detached workers cannot outlive a command.\n`;
  return (
    `---\nname: cospan-jobs\ndescription: ${desc}\nuser-invocable: false\n---\n\n` +
    `# cospan-jobs (Antigravity Host Protocol)\n\n` +
    `Manage detached \`cospan\` jobs and trajectories recorded for the current workspace ` +
    `(stored out-of-tree under \`~/.cospan/trajectories/\`):\n\n` +
    waitLines +
    `- \`${cmd} observe <id>\` — immediate <= 8 KiB JSON activity snapshot with \`phase\` and ` +
    `\`touched_files\` (never consumes \`result\`).\n` +
    `- \`${cmd} result <id>\` — print stored deliverable of a completed job.\n` +
    `- \`${cmd} continue (--id <id> | --last [--to <target>]) [--wait] --prompt "..."\` — ` +
    `resume the recorded target session in a linked job.\n` +
    `- \`${cmd} cancel <id>\` — terminate a running worker and its descendant process group ` +
    `safely.\n` +
    `- \`${cmd} status [id]\` — list recent jobs or inspect one job record.\n` +
    `- \`${cmd} flow <name|path>${useInlineWait ? ' --wait' : ''} --prompt "..."\` — launch ` +
    `programmable cross-harness workflows (inspect stage profiles via \`flow trace [<id>]\`).\n` +
    `- \`${cmd} config\` — inspect effective config & model mappings (\`~/.cospan/config.json\` ` +
    `+ \`<workspace>/.cospan/config.json\`).\n`
  );
}

export function renderAgySidecarManifest({ sidecarServerPath = SIDECAR_SERVER_PATH } = {}) {
  return {
    command: process.execPath,
    args: [sidecarServerPath],
    restart_policy: 'always',
    display_name: 'Cospan',
    description:
      'Live workspace delegation board for Cospan tasks across Antigravity, Codex, ' +
      'Claude Code, DeepSeek Harness, and Grok Build.',
    has_web_ui: true,
    agent_permissions: {
      allows_user_interactions: false,
    },
    ui_config: {
      display_name: 'Cospan',
      views: [
        {
          path: '/',
          entrypoint: 'SIDECAR_UI_ENTRYPOINT_AUX_PANE',
          title: 'Cospan',
        },
        {
          path: '/',
          entrypoint: 'SIDECAR_UI_ENTRYPOINT_SIDEBAR',
          title: 'Cospan',
        },
      ],
    },
  };
}

function renderCodexMcpDetails(targetId, doc) {
  return (
    `## 1. Preferred Path: Bundled \`cospan\` MCP Tools\n\n` +
    `Always prefer the bundled \`cospan\` MCP tools over raw shell command calls—they run ` +
    `outside host command sandboxing and block cleanly inside a single tool call without polling ` +
    `overhead:\n\n` +
    `1. **Dispatch (\`cospan_send\`):**\n` +
    `   Call MCP tool \`cospan_send\` with:\n` +
    `   - \`cwd\`: **required** absolute path of your current repository/workspace\n` +
    `   - \`to\`: \`"${targetId}"\`\n` +
    `   - \`prompt\`: your task instructions\n` +
    `   - \`readonly\`: \`true\` for read-only inspection/review, \`false\` (default) when file ` +
    `edits are allowed\n` +
    `   - \`restricted\` *(optional)*: \`true\` to opt into strict OS sandboxing (defaults to ` +
    `\`unrestricted\`)\n` +
    `   - \`model\` *(optional)* / \`effort\` *(optional)* / \`raw\` *(optional)* / ` +
    `\`timeout\` *(optional, e.g. \`"60m"\`)*\n` +
    `   - ${formatModelsContractNote(targetId, doc)}\n\n` +
    `2. **Collect (\`cospan_wait\`):**\n` +
    `   Call MCP tool \`cospan_wait\` with ` +
    `\`{ "cwd": "<workspace>", "id": "<job_id>", "timeout": "20m" }\` (or ` +
    `\`{ "cwd": "<workspace>", "ids": ["<id1>", "<id2>"], "timeout": "20m" }\` for batch ` +
    `WaitAll).\n` +
    `   - \`cospan_wait\` blocks quietly until the detached worker(s) finish and returns ` +
    `\`status\` + full deliverable outputs in one shot.\n` +
    `   - **Batch vs. separate \`cospan_wait\`:** pass \`ids: [id1, id2, ...]\` when the next ` +
    `step needs all parallel outputs together (e.g., merging multi-module reviews or validating ` +
    `parallel subtasks together)—wakes the host only once. Issue separate \`cospan_wait\` calls ` +
    `when parallel jobs are independent with uneven runtimes (e.g., 2 min vs. 15 min) and you ` +
    `want to act on whichever finishes first.\n` +
    `   - If \`exit_code === 2\` (\`status === "running"\`), call \`cospan_wait\` again ` +
    `(batch timeout returns bounded <= 8 KiB JSON without duplicating completed bodies).\n` +
    `   - If \`exit_code === 5\` (\`status === "attention"\`), ask the user before calling ` +
    `\`cospan_continue\`.\n\n` +
    `3. **Follow-up / Peek / Fast Q&A:**\n` +
    `   - Multi-turn continuation in the same ${targetId} session: \`cospan_continue\` ` +
    `(\`cwd\`, \`id\` or \`last: true\`, \`prompt\` with only the delta instruction) -> ` +
    `then \`cospan_wait\` on the new job ID.\n` +
    `   - Mid-flight bounded snapshot (<= 8 KiB JSON with \`phase\` and \`touched_files\`): ` +
    `\`cospan_observe\` (\`cwd\`, \`id\`).\n` +
    `   - Fast zero-tool foreground Q&A: \`cospan_ask\` (\`cwd\`, \`to: "${targetId}"\`, ` +
    `\`prompt\`).\n` +
    `   - Cancel: \`cospan_cancel\` (\`cwd\`, \`id\`).\n\n`
  );
}

export function renderCodexHostTargetSkill({ targetId, cospanBin }) {
  const doc = TARGET_DOCS[targetId];
  const cmd = cliCommandPrefix(cospanBin);
  const selfNote =
    targetId === 'codex'
      ? ' Use when you need explicit model/effort selection or an isolated detached ' +
        'cospan session.'
      : '';
  const desc =
    `Point-to-point headless delegation to ${doc.title} via cospan ($cospan:${targetId}). ` +
    `${doc.strengths} Model shortcuts include ${formatTargetModelShortcuts(targetId)}.${selfNote}`;
  const extraSection = renderCodexTargetExtraSection(targetId);
  return (
    `---\nname: ${targetId}\ndescription: ${desc}\n---\n\n` +
    `# $cospan:${targetId} — Delegate to ${doc.title}\n\n` +
    `\`$cospan:${targetId}\` is a **persona-free** point-to-point delegation primitive. State ` +
    `the concrete task directly in \`prompt\`, and select \`readonly: true\` ` +
    `(research/review/verification) vs \`readonly: false\` (default writable workspace edits). ` +
    `Runs \`unrestricted\` by default unless \`restricted: true\` or \`config.json\` opts into ` +
    `OS sandboxing.\n\n` +
    renderCodexMcpDetails(targetId, doc) +
    `4. **Result Handling & Evidence Boundaries:**\n` +
    `   - Preserve ${targetId}'s \`file:line\` citations, observed facts vs inferences, ` +
    `and severity ordering verbatim.\n` +
    `   - Never mask a failed or incomplete delegation with a silent host-side ` +
    `substitute—surface the delegation failure first.\n` +
    `   - When \`readonly: true\` was used for a review, present the findings before ` +
    `auto-applying controversial edits if the user only asked for a review.\n\n` +
    `## 2. CLI Fallback (only if \`cospan\` MCP server is unavailable)\n\n` +
    `Run unsandboxed in your workspace directory:\n` +
    `\`\`\`bash\n${cmd} send --to ${targetId} [--readonly] --prompt "<task>"\n` +
    `${cmd} wait <job-id...> --timeout 10m\n\`\`\`\n` +
    extraSection
  );
}

export function renderCodexHostJobsSkill() {
  return (
    `---\nname: jobs\ndescription: Internal lifecycle reference for cospan detached jobs ` +
    `inside Codex.\nuser-invocable: false\n---\n\n` +
    `# cospan:jobs (Codex Host Protocol)\n\n` +
    `Use the \`cospan\` MCP tools with \`cwd\` set to your active workspace root ` +
    `(state & trajectories live under \`~/.cospan/trajectories/\`):\n` +
    `- \`cospan_wait\` — block cleanly on a single \`id\` or batch WaitAll \`ids: [...]\` ` +
    `(batch when all parallel outputs are needed together; separate calls when runtimes are ` +
    `uneven and you want to act on whichever finishes first).\n` +
    `- \`cospan_observe\` — bounded <= 8 KiB JSON progress snapshot without reading the full ` +
    `result body.\n` +
    `- \`cospan_continue\` — continue a prior \`job_id\`'s native conversation thread ` +
    `(or \`last: true\`).\n` +
    `- \`cospan_result\` — read the stored output of a finished \`job_id\`.\n` +
    `- \`cospan_cancel\` — cancel a running \`job_id\`.\n` +
    `- \`cospan_status\` — list recorded jobs for \`cwd\`.\n` +
    `- \`cospan_flow\` — launch, list, or inspect traces of programmable cross-harness ` +
    `workflows.\n`
  );
}

export function renderGrokSearchReference() {
  return (
    `# Real-Time Web & X Research via Grok Build\n\n` +
    `Use the standard dispatch, wait, and continue flow in \`SKILL.md\` to leverage Grok Build's ` +
    `built-in live search tools.\n\n` +
    `- **Built-in web tools**: \`web_search\`, \`web_fetch\`, \`open_page\`, and ` +
    `\`open_page_with_find\`.\n` +
    `- **Built-in live X tools**: \`x_keyword_search\`, \`x_semantic_search\`, ` +
    `\`x_user_search\`, and \`x_thread_fetch\`.\n` +
    `- **Recommended flags**: Keep \`readonly\` enabled (\`--readonly\` / \`readonly: true\`); ` +
    `omit \`model\` (\`inherit\`) or pass \`fast\` verbatim; use \`effort\` \`low\` for quick ` +
    `lookups or \`high\` for deeper synthesis; follow up in the same thread via \`continue\`.\n` +
    `- **Auth & network boundary**: Requires a signed-in \`grok\` CLI (\`grok login\`) with ` +
    `network access. Never run interactive \`grok login\` from an agent turn.\n` +
    `- **Citation discipline**: Ask for exact URLs, post/thread links, dates/timestamps, and ` +
    `verbatim quotes; separate verified external facts from local \`file:line\` observations; ` +
    `report offline, missing, or blocked lookups explicitly without guessing.\n`
  );
}
