import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  cospanHomeDir,
  realpathNative,
  workspaceTrajectoryDir,
} from '../../runtime/targets/config.mjs';
import { readTextRetry } from '../../runtime/jobs/state-lock.mjs';
import { resolveFamilyTrajectories } from '../../runtime/jobs/repo-family.mjs';
import { callerSessionFor, inheritBoardSpecs } from './board-spec.mjs';
import { pidAlive } from '../../runtime/jobs/store.mjs';

// Cache file projections by version. An inventory drops snapshots for paths it no longer visits.
const snapshots = new Map();

const readJson = (file) => JSON.parse(readTextRetry(file));

function readSnapshot(file, project, read = readJson) {
  try {
    const stat = fs.statSync(file);
    const cached = snapshots.get(file);
    if (cached?.mtimeMs === stat.mtimeMs && cached.ino === stat.ino && cached.size === stat.size) {
      return cached.value;
    }
    const value = project(read(file), cached?.value);
    snapshots.set(file, { mtimeMs: stat.mtimeMs, ino: stat.ino, size: stat.size, value });
    return value;
  } catch {
    snapshots.delete(file);
    return null;
  }
}

export function trajectoryHeaders(dir) {
  return (
    readSnapshot(path.join(dir, 'state.json'), (state, previous) => {
      const jobs = Array.isArray(state?.jobs)
        ? state.jobs.filter((j) => typeof j?.id === 'string')
        : [];
      inheritBoardSpecs(jobs, previous);
      return jobs;
    }) || []
  );
}

function children(dir) {
  try {
    return fs.readdirSync(dir, { withFileTypes: true });
  } catch (error) {
    if (error.code === 'ENOENT' || error.code === 'ENOTDIR') return [];
    throw error;
  }
}

function canonical(dir) {
  try {
    return realpathNative(dir);
  } catch {
    return path.resolve(dir);
  }
}

function absolutePath(input) {
  if (typeof input !== 'string' || !input.trim()) return null;
  try {
    const value = input.startsWith('file://') ? fileURLToPath(input) : input.trim();
    return path.isAbsolute(value) ? path.resolve(value) : null;
  } catch {
    return null;
  }
}

// Git pointers and config can change independently of both state.json and repo-index.
function gitMetadata(file, project, visited) {
  visited?.add(file);
  return readSnapshot(file, project, readTextRetry);
}

function checkoutGitDir(root, visited) {
  const marker = path.join(root, '.git');
  const stat = fs.statSync(marker, { throwIfNoEntry: false });
  if (stat?.isDirectory()) return canonical(marker);
  if (!stat?.isFile()) return null;
  return gitMetadata(
    marker,
    (text) => {
      const pointer = /^gitdir:\s*(.+)$/mu.exec(text)?.[1].trim();
      return pointer ? canonical(path.resolve(root, pointer)) : null;
    },
    visited
  );
}

function layoutSettings(text) {
  let section;
  const flags = {};
  for (const line of text.split(/\r?\n/u)) {
    if (/^\s*\[/u.test(line)) {
      section = /^\s*\[(core|extensions)\]\s*(?:[#;].*)?$/iu.exec(line)?.[1].toLowerCase();
      continue;
    }
    const match = /^\s*(bare|worktreeconfig)(?:\s*=\s*"?([\w+-]*)"?)?\s*(?:[#;].*)?$/iu.exec(line);
    if (!match) continue;
    const key = match[1].toLowerCase();
    if (
      (section === 'core' && key === 'bare') ||
      (section === 'extensions' && key === 'worktreeconfig')
    ) {
      flags[key] = match[2] === undefined || /^(?:true|yes|on|1)$/iu.test(match[2]);
    }
  }
  return flags;
}

function defaultSource(common, visited) {
  const base = gitMetadata(path.join(common, 'config'), layoutSettings, visited);
  const local = base?.worktreeconfig
    ? gitMetadata(path.join(common, 'config.worktree'), layoutSettings, visited)
    : null;
  if (local?.bare ?? base?.bare) return common;
  return path.basename(common) === '.git' ? path.dirname(common) : null;
}

// A brand-new active worktree can predate its first repo-index registration.
function workspaceIdentity(input, visited) {
  const candidate = canonical(input);
  const stat = fs.statSync(candidate, { throwIfNoEntry: false });
  if (!stat) return { root: candidate, common: null };
  let dir = stat.isFile() ? path.dirname(candidate) : candidate;
  while (true) {
    const gitDir = checkoutGitDir(dir, visited);
    if (gitDir) {
      const common = gitMetadata(
        path.join(gitDir, 'commondir'),
        (text) => canonical(path.resolve(gitDir, text.trim())),
        visited
      );
      if (!common) return { root: dir, common: gitDir, source: dir };
      return { root: dir, common, source: defaultSource(common, visited) };
    }
    const parent = path.dirname(dir);
    if (parent === dir) return { root: candidate, common: null };
    dir = parent;
  }
}

function parseRegistration(record) {
  const common = absolutePath(record?.common_git_dir);
  if (!common || !Array.isArray(record.trajectories)) return null;
  const registered = new Map();
  for (const item of record.trajectories) {
    const root = absolutePath(item?.workspace_root);
    const trajectory = absolutePath(item?.trajectory_dir);
    if (root && trajectory) registered.set(trajectory, root);
  }
  return { common, registered };
}

function familyRegistrations(home, visited) {
  const byTrajectory = new Map();
  const dir = path.join(home, 'repo-index');
  for (const file of children(dir)) {
    if (!file.isFile() || !file.name.endsWith('.json')) continue;
    const filePath = path.join(dir, file.name);
    visited.add(filePath);
    const record = readSnapshot(filePath, parseRegistration);
    if (!record) continue;
    const { common, registered } = record;
    // A primary checkout points directly to common. A linked checkout points to its own
    // administration directory. Resolve this against the current filesystem on each inventory.
    const source =
      [...registered.values()].find((root) => checkoutGitDir(root, visited) === common) ||
      defaultSource(common, visited);
    if (source) byTrajectory.set(workspaceTrajectoryDir(source), { root: source, common, source });
    for (const [trajectory, root] of registered) {
      byTrajectory.set(trajectory, { root, common, source });
    }
  }
  return byTrajectory;
}

function isRunning(job) {
  return job.status === 'running' && (!job.pid || pidAlive(job.pid));
}

const inferredRoots = new WeakMap();

function inferredRoot(jobs, trajectory) {
  if (inferredRoots.has(jobs)) return inferredRoots.get(jobs);
  const job = jobs.find((j) => absolutePath(j?.workspace_root) || absolutePath(j?.cwd));
  const cwd = absolutePath(job?.workspace_root) || absolutePath(job?.cwd);
  let root = cwd;
  // Older records carry only the launch cwd, which can be a subdirectory of the stored root.
  while (root && workspaceTrajectoryDir(root) !== trajectory) {
    const parent = path.dirname(root);
    root = parent === root ? null : parent;
  }
  const resolved = cwd && canonical(root || cwd);
  inferredRoots.set(jobs, resolved);
  return resolved;
}

function inferredIdentity(jobs, trajectory, commonDirs, visited) {
  const root = inferredRoot(jobs, trajectory);
  if (!root) return null;
  const gitDir = commonDirs.size ? checkoutGitDir(root, visited) : null;
  return commonDirs.has(gitDir) ? { root, common: gitDir, source: root } : { root, common: null };
}

function addEntry(families, identity, trajectoryDir, jobs, pinned = false) {
  const { root, common, source } = identity;
  const key = common || root;
  let family = families.get(key);
  if (!family) {
    family = { source, pinned: false, entries: new Map() };
    families.set(key, family);
  }
  if (source && (!family.source || root === source)) family.source = source;
  if (pinned) family.pinned = true;
  family.entries.set(root, { workspace_root: root, trajectory_dir: trajectoryDir, jobs });
}

function finalizeFamily(family) {
  const entries = [...family.entries.values()];
  const source = family.source;
  // Prefer checkouts with recorded history when the primary is gone. Pinning a fresh, empty
  // worktree should not move that history or change the owner used by placeholder actions.
  const roots = entries
    .sort(
      (a, b) =>
        Number(b.jobs.length > 0) - Number(a.jobs.length > 0) ||
        a.workspace_root.localeCompare(b.workspace_root)
    )
    .map((entry) => entry.workspace_root);
  const surviving =
    source && fs.existsSync(source) ? source : roots.find((root) => fs.existsSync(root));
  if (!family.pinned && !entries.some((e) => e.jobs.length)) return null;
  const listed = Boolean(family.pinned || surviving);
  const root = surviving || source || roots[0];
  for (const entry of entries) {
    entry.repo_root = root;
    entry.repo_exists = Boolean(surviving);
    entry.is_primary = entry.workspace_root === root;
    entry.worktree_name = entry.is_primary ? null : path.basename(entry.workspace_root);
  }
  return { workspace_root: root, entries, pinned: family.pinned, listed };
}

function inventory(inputs) {
  const home = cospanHomeDir();
  const visited = new Set();
  const registrations = familyRegistrations(home, visited);
  const families = new Map();
  for (const input of Array.isArray(inputs) ? inputs : [inputs]) {
    const dir = absolutePath(input);
    if (!dir) continue;
    const identity =
      registrations.get(workspaceTrajectoryDir(dir)) || workspaceIdentity(dir, visited);
    const trajectory = workspaceTrajectoryDir(identity.root);
    const registered = registrations.get(trajectory) || identity;
    registrations.set(trajectory, registered);
    if (registered.source) {
      const root = registered.source;
      registrations.set(workspaceTrajectoryDir(root), { ...registered, root });
    }
    addEntry(families, registered, trajectory, [], true);
  }
  const commonDirs = new Set(
    [...registrations.values()].map((entry) => entry.common).filter(Boolean)
  );
  const base = path.join(home, 'trajectories');
  for (const dir of children(base)) {
    if (!dir.isDirectory()) continue;
    const trajectory = path.join(base, dir.name);
    visited.add(path.join(trajectory, 'state.json'));
    const jobs = trajectoryHeaders(trajectory);
    const identity =
      registrations.get(trajectory) || inferredIdentity(jobs, trajectory, commonDirs, visited);
    if (identity) addEntry(families, identity, trajectory, jobs);
  }
  for (const file of snapshots.keys()) if (!visited.has(file)) snapshots.delete(file);
  return [...families.values()].map(finalizeFamily).filter(Boolean);
}

export function normalizeBoardKind(kind) {
  return kind === 'flow' || kind === 'job' ? kind : 'all';
}

function tempRoots() {
  const raw = [os.tmpdir()];
  if (process.platform !== 'win32') {
    raw.push('/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp');
  }
  const roots = new Set();
  for (const dir of raw) {
    if (!dir) continue;
    const resolved = path.resolve(dir);
    roots.add(resolved);
    roots.add(canonical(resolved));
  }
  return [...roots];
}

function isInsideRoot(target, base) {
  const a = process.platform === 'win32' ? base.toLowerCase() : base;
  const b = process.platform === 'win32' ? target.toLowerCase() : target;
  const rel = path.relative(a, b);
  return rel === '' || (rel !== '..' && !rel.startsWith(`..${path.sep}`) && !path.isAbsolute(rel));
}

function isTempPath(dir, roots) {
  const resolved = path.resolve(dir);
  const real = canonical(resolved);
  return roots.some((base) => isInsideRoot(resolved, base) || isInsideRoot(real, base));
}

export function groupJobHeaders(entries) {
  const groups = new Map();
  const seen = new Set();
  for (const entry of entries) {
    for (const job of entry.jobs) {
      if (!job?.id || seen.has(job.id)) continue;
      seen.add(job.id);
      const isFlow = job.target === 'flow' || Boolean(job.flow_id && job.flow_id !== job.id);
      const id = job.target === 'flow' ? job.id : job.flow_id || job.id;
      let group = groups.get(id);
      if (!group) {
        group = {
          id,
          kind: isFlow ? 'flow' : 'job',
          members: [],
          running: false,
          started: 0,
          latest: 0,
        };
        groups.set(id, group);
      } else if (isFlow) {
        group.kind = 'flow';
      }
      group.members.push({ job, entry });
      if (isRunning(job)) group.running = true;
      const started = Date.parse(job.started_at) || 0;
      group.started = job.id === id ? started : group.started || started;
      group.latest = Math.max(group.latest, started, Date.parse(job.finished_at) || 0);
    }
  }
  for (const group of groups.values()) assignGroupOwner(group);
  return [...groups.values()];
}

function assignGroupOwner(group) {
  let parent;
  let firstRoot;
  let survivingRoot;
  // A placeholder's owner stays stable across changes in active-root or member order.
  for (const { job, entry } of group.members) {
    const root = entry.repo_root;
    if (job.id === group.id) parent = entry;
    if (!firstRoot || root < firstRoot) firstRoot = root;
    if (entry.repo_exists && (!survivingRoot || root < survivingRoot)) survivingRoot = root;
  }
  group.owner = parent?.repo_root || survivingRoot || firstRoot;
  group.displayRoot = parent?.repo_exists ? group.owner : survivingRoot || group.owner;
}

export function matchesSession(group, session) {
  if (!session) return false;
  return (
    group.members.some(({ job }) => job.caller_session_id === session) ||
    group.members.some(({ job }) => !job.caller_session_id && callerSessionFor(job) === session)
  );
}

function describeRepo(family) {
  let running = 0;
  let latest = 0;
  const counts = {
    flow: { total: 0, running: 0 },
    job: { total: 0, running: 0 },
  };
  for (const group of family.groups) {
    // Counts use the same top-level cards as pagination. A flow can have many running stages.
    const run = Number(group.running);
    running += run;
    const bucket = counts[group.kind === 'flow' ? 'flow' : 'job'];
    bucket.total += 1;
    bucket.running += run;
    latest = Math.max(latest, group.latest);
  }
  return {
    workspace_root: family.workspace_root,
    label: path.basename(family.workspace_root) || family.workspace_root,
    pinned: family.pinned,
    running,
    total: family.groups.length,
    counts,
    latest_at: latest ? new Date(latest).toISOString() : null,
  };
}

function catalog(inputs) {
  const families = inventory(inputs);
  const byOwner = new Map();
  for (const family of families) {
    family.groups = [];
    family.flowsDisplayedElsewhere = new Map();
    family.foreignFlowIds = new Set();
    family.pageEntries = new Set(family.entries);
    byOwner.set(family.workspace_root, family);
  }
  const groups = groupJobHeaders(families.flatMap((family) => family.entries));
  for (const group of groups) {
    if (group.owner !== group.displayRoot) {
      byOwner.get(group.owner).flowsDisplayedElsewhere.set(group.id, group);
    }
    const page = byOwner.get(group.displayRoot);
    page.groups.push(group);
    for (const { entry } of group.members) {
      page.pageEntries.add(entry);
      if (entry.repo_root !== group.displayRoot)
        byOwner.get(entry.repo_root).foreignFlowIds.add(group.id);
    }
  }
  return families;
}

// One sidebar poll fans out to several repo page requests. Reuse only its family membership;
// each page stats its own state files so newly finished jobs are visible immediately.
let lastCatalog;
const catalogKey = (roots) => JSON.stringify([cospanHomeDir(), roots]);
function lookupFamilies(roots) {
  if (lastCatalog?.key === catalogKey(roots) && Date.now() - lastCatalog.at < 2000) {
    return lastCatalog.families;
  }
  return catalog(roots);
}

export function listGlobalRepos(inputs = process.cwd(), { callerSessionId } = {}) {
  const families = catalog(inputs);
  lastCatalog = { key: catalogKey(inputs), families, at: Date.now() };
  const session = typeof callerSessionId === 'string' ? callerSessionId.trim() : null;
  const sessionCount = families.reduce(
    (count, f) => count + f.groups.filter((g) => matchesSession(g, session)).length,
    0
  );
  const repos = families
    .filter((f) => f.pinned || (f.groups.length && (f.listed || f.groups.some((g) => g.running))))
    .map(describeRepo);
  const names = new Set();
  const duplicates = new Set();
  for (const { label } of repos) {
    if (names.has(label)) duplicates.add(label);
    names.add(label);
  }
  for (const repo of repos) {
    if (duplicates.has(repo.label))
      repo.label = path.join(path.basename(path.dirname(repo.workspace_root)), repo.label);
  }
  const tmpRoots = tempRoots();
  const pinnedInTemp = repos.some((r) => r.pinned && isTempPath(r.workspace_root, tmpRoots));
  for (const repo of repos) {
    repo.temporary = Boolean(
      !pinnedInTemp && !repo.pinned && !repo.running && isTempPath(repo.workspace_root, tmpRoots)
    );
  }
  repos.sort((a, b) => {
    if (a.pinned || b.pinned) return Number(b.pinned) - Number(a.pinned);
    if (a.temporary !== b.temporary) return Number(a.temporary) - Number(b.temporary);
    return (
      Number(Boolean(b.running)) - Number(Boolean(a.running)) ||
      (b.latest_at || '').localeCompare(a.latest_at || '') ||
      a.label.localeCompare(b.label)
    );
  });
  return { repos, session_count: sessionCount };
}

function containsRoot(family, root) {
  const target = canonical(root);
  return (
    family.workspace_root === target ||
    family.entries.some((entry) => entry.workspace_root === target)
  );
}

export function resolveSidebarRepo(roots, repo) {
  const root = absolutePath(repo);
  return (
    (root && lookupFamilies(roots).find((family) => containsRoot(family, root))?.workspace_root) ||
    null
  );
}

function membersInFamily(family, id) {
  const group = family.flowsDisplayedElsewhere.get(id) || family.groups.find((g) => g.id === id);
  if (group) return [...new Set(group.members.map((m) => m.entry))];
  // A job selected inside a flow must belong to this repo. A foreign parent's flow_id alone
  // never authorizes deleting these children.
  return family.entries.filter((e) => e.jobs.some((j) => j.id === id));
}

export function resolveSidebarJobRoot(roots, repo, id) {
  if (repo == null) {
    let childOnlyRoot = null;
    // Legacy detail/action calls discover live sibling worktrees even without a repo-index file.
    for (const input of Array.isArray(roots) ? roots : [roots]) {
      const dir = absolutePath(input);
      if (!dir) continue;
      const { root } = workspaceIdentity(dir);
      for (const entry of resolveFamilyTrajectories(root)) {
        const jobs = trajectoryHeaders(entry.trajectory_dir);
        if (jobs.some((j) => j.id === id)) return root;
        if (!childOnlyRoot && jobs.some((j) => j.flow_id === id)) childOnlyRoot = root;
      }
    }
    return childOnlyRoot;
  }
  const target = absolutePath(repo);
  if (!target) return null;
  const family = catalog(roots).find((f) => containsRoot(f, target));
  if (!family) return null;
  const entries = membersInFamily(family, id);
  const exact = entries.find((e) => e.jobs.some((j) => j.id === id));
  return exact?.workspace_root || (entries.length ? family.workspace_root : null);
}

// Consult fresh headers before a mutation. Only a flow owned by the validated repository can
// extend an action to the exact trajectories containing its recorded children.
export function flowMemberEntries(roots, id) {
  return catalog(roots)
    .filter((f) => f.pinned)
    .flatMap((f) => membersInFamily(f, id));
}

export function globalBoardPage(roots, repo) {
  const families = repo ? lookupFamilies(roots) : catalog(roots);
  const workspace = families.find((f) => f.pinned)?.workspace_root || '';
  if (!repo) {
    return { workspace, groups: families.flatMap((f) => f.groups) };
  }
  const target = absolutePath(repo);
  const family = families.find((f) => containsRoot(f, target));
  if (!family) return { workspace, groups: [] };
  const entries = [...family.pageEntries].map((entry) => ({
    ...entry,
    jobs: trajectoryHeaders(entry.trajectory_dir),
  }));
  // Rehydrate the whole flow once, on the page selected from its complete membership.
  const groups = groupJobHeaders(entries).filter(
    (g) => g.displayRoot === family.workspace_root && !family.foreignFlowIds.has(g.id)
  );
  return { workspace, groups };
}
