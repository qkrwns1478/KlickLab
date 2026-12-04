import { getToken } from '../../utils/storage';

export type McpExpiresInDays = 7 | 30 | 90 | 365;

export interface McpToken {
  id: string;
  name: string;
  tokenPrefix: string;
  scope: string;
  expiresAt: string;
  lastUsedAt: string | null;
  createdAt: string;
  revokedAt: string | null;
}

export interface IssuedMcpToken extends Omit<McpToken, 'lastUsedAt' | 'revokedAt'> {
  /** 발급 응답에서만 받을 수 있는 전체 토큰 값 */
  token: string;
}

const headers = (): Record<string, string> => ({
  'Content-Type': 'application/json',
  Authorization: `Bearer ${getToken() ?? ''}`,
});

export function mcpErrorMessage(e: unknown, fallback = '요청에 실패했습니다.'): string {
  if (e instanceof TypeError) return '서버에 연결할 수 없습니다.';
  return e instanceof Error && e.message ? e.message : fallback;
}

async function ensureOk(res: Response): Promise<Response> {
  if (res.ok) return res;
  if (res.status === 401) throw new Error('로그인이 만료되었습니다. 다시 로그인해 주세요.');
  let detail = '';
  try {
    const body = await res.json();
    const m = body?.message ?? body?.detail ?? body?.error;
    if (typeof m === 'string') detail = m;
  } catch {
    // 본문이 JSON 이 아니면 상태 코드만 쓴다
  }
  if (detail) throw new Error(detail);
  if (res.status === 404) throw new Error('토큰을 찾을 수 없습니다.');
  if (res.status === 409) throw new Error('활성 토큰은 최대 10개까지 만들 수 있습니다.');
  throw new Error(`요청에 실패했습니다 (${res.status})`);
}

export async function listMcpTokens(): Promise<McpToken[]> {
  const res = await ensureOk(await fetch('/api/mcp/tokens', { headers: headers() }));
  return res.json();
}

export async function createMcpToken(name: string, expiresInDays: McpExpiresInDays): Promise<IssuedMcpToken> {
  const res = await ensureOk(
    await fetch('/api/mcp/tokens', {
      method: 'POST',
      headers: headers(),
      body: JSON.stringify({ name, expiresInDays }),
    }),
  );
  return res.json();
}

export async function revokeMcpToken(id: string): Promise<void> {
  await ensureOk(await fetch(`/api/mcp/tokens/${encodeURIComponent(id)}`, { method: 'DELETE', headers: headers() }));
}

/** 에이전트의 MCP 서버(/mcp)를 가리키는 절대 URL. 대시보드와 같은 origin 의 프록시를 거친다. */
export const mcpEndpointUrl = (): string => `${window.location.origin}/mcp`;
