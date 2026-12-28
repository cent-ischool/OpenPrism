import type { Session } from './helpers';

// The stand-in for GitHub (apps/api/common/fakegithub.py) and what the GitHub specs do through the API.

export const TOKEN = 'github_pat_demo_0000000000_fake'; // DEMO_TOKEN there
const FAKE = process.env.E2E_GITHUB_URL || 'http://localhost:9098';
const base = () => process.env.E2E_BASE_URL || 'http://localhost:5173';

async function json(res: Response) {
  if (!res.ok) throw new Error(`${res.url}: ${res.status} ${await res.text()}`);
  return res.json() as Promise<Record<string, unknown>>;
}

/** A commit from another computer (null deletes). Makes the repository if there is none. */
export async function pushElsewhere(repo: string, files: Record<string, string | Buffer | null>) {
  const encoded = Object.fromEntries(Object.entries(files).map(([p, v]) => [p, v === null ? null : Buffer.from(v).toString('base64')]));
  const out = await json(await fetch(`${FAKE}/_fake/commit`, { method: 'POST', body: JSON.stringify({ repo, files: encoded }) }));
  return out.commit as string;
}

/** What a `git pull` on another computer would bring. */
export async function onGitHub(repo: string) {
  const out = await json(await fetch(`${FAKE}/_fake/files?repo=${encodeURIComponent(repo)}`)) as
    { commit: string; message: string; author: string; files: Record<string, string> };
  return { ...out, files: Object.fromEntries(Object.entries(out.files).map(([p, v]) => [p, Buffer.from(v, 'base64').toString()])) };
}

/** A call to the API; one that starts a job answers with the job's result. */
export async function api(session: Session, path: string, body?: unknown, method = body === undefined ? 'GET' : 'POST') {
  const headers = { 'content-type': 'application/json', authorization: `Bearer ${session.access}` };
  const out = await json(await fetch(`${base()}${path}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }));
  if (!out.jobId) return out;
  for (;;) {
    const job = await json(await fetch(`${base()}/api/jobs/${out.jobId as string}`, { headers }));
    if (job.status === 'failed') throw new Error(String(job.error));
    if (job.status === 'success') return job.result as Record<string, unknown>;
    await new Promise((done) => setTimeout(done, 200));
  }
}

export const projectApi = (session: Session, id: string, path: string, body?: unknown, method?: string) => api(session, `/api/projects/${id}${path}`, body, method);
export const connectGitHub = (session: Session) => api(session, '/api/integrations/github', { token: TOKEN }, 'PUT');
export async function importFromGitHub(session: Session, repo: string, folder: string, workspaceId?: string) {
  return (await api(session, '/api/projects/import-github', { repo, branch: 'main', folder, workspaceId })).projectId as string;
}
