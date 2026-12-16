import fs from 'node:fs';

function parseProcId(value) {
  if (!/^\d+$/.test(value)) return null;
  const id = Number(value);
  return Number.isSafeInteger(id) ? id : null;
}

export function parseLinuxProcStat(stat) {
  if (typeof stat !== 'string') return null;
  const commStart = stat.indexOf('(');
  const commEnd = stat.lastIndexOf(')');
  if (commStart < 0 || commEnd <= commStart) return null;
  const prefix = /^(\d+)\s+$/.exec(stat.slice(0, commStart));
  const pid = parseProcId(prefix?.[1]);
  const suffix = stat.slice(commEnd + 1);
  if (pid === null || pid === 0 || !/^\s/.test(suffix)) return null;

  // State is field 3. The name in field 2 can contain whitespace and parentheses.
  const fields = suffix.trim().split(/\s+/, 20);
  const parent = parseProcId(fields[1]);
  const group = parseProcId(fields[2]);
  const starttime = fields[19];
  if (
    !/^[A-Za-z]$/.test(fields[0]) ||
    parent === null ||
    group === null ||
    !/^\d+$/.test(starttime)
  ) {
    return null;
  }
  return { pid, parent, group, born: `ticks:${BigInt(starttime)}` };
}

function readProcStat(pid, procFs) {
  const row = parseLinuxProcStat(procFs.readFileSync(`/proc/${pid}/stat`, 'utf8'));
  return row?.pid === pid ? row : null;
}

export function linuxProcessTable(procFs = fs) {
  let entries;
  try {
    entries = procFs.readdirSync('/proc');
  } catch {
    return null;
  }
  const rows = [];
  for (const entry of entries) {
    const pid = parseProcId(entry);
    if (!pid) continue;
    try {
      const row = readProcStat(pid, procFs);
      if (row) rows.push(row);
    } catch {
      // A PID can disappear or be inaccessible between listing and reading.
    }
  }
  return rows.length > 0 ? rows : null;
}

export function linuxProcessIdentity(pid, procFs = fs) {
  try {
    return readProcStat(pid, procFs);
  } catch {
    // Probe our own stat only on failure to distinguish a missing PID from unavailable procfs.
    try {
      procFs.accessSync('/proc/self/stat', fs.constants.R_OK);
      return null;
    } catch {
      return undefined; // Let the caller fall back to ps.
    }
  }
}
