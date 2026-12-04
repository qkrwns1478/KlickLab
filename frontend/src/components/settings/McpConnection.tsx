import React, { useCallback, useEffect, useState } from 'react';
import dayjs from 'dayjs';
import { Check, Copy, KeyRound, Plug, Trash2, X } from 'lucide-react';
import Toast from '../ui/Toast';
import {
  createMcpToken,
  listMcpTokens,
  mcpEndpointUrl,
  mcpErrorMessage,
  revokeMcpToken,
  type IssuedMcpToken,
  type McpExpiresInDays,
  type McpToken,
} from './mcpApi';

const EXPIRY_OPTIONS: McpExpiresInDays[] = [7, 30, 90, 365];
const TOKEN_PLACEHOLDER = '<토큰>';

type TokenStatus = 'active' | 'expired' | 'revoked';

const STATUS_LABEL: Record<TokenStatus, string> = { active: '활성', expired: '만료', revoked: '폐기' };
const STATUS_STYLE: Record<TokenStatus, string> = {
  active: 'bg-green-100 text-green-800',
  expired: 'bg-yellow-100 text-yellow-800',
  revoked: 'bg-gray-200 text-gray-600',
};

const statusOf = (t: McpToken): TokenStatus =>
  t.revokedAt ? 'revoked' : dayjs(t.expiresAt).isBefore(dayjs()) ? 'expired' : 'active';

const fmt = (iso: string | null) => (iso ? dayjs(iso).format('YYYY-MM-DD HH:mm') : '-');

const CopyBox: React.FC<{ text: string; onCopy: (text: string) => void; tone?: 'gray' | 'amber' }> = ({
  text,
  onCopy,
  tone = 'gray',
}) => (
  <div className="relative">
    <pre
      style={{ paddingRight: '5.5rem' }}
      className={`p-3 rounded-lg text-sm overflow-x-auto ${
        tone === 'amber' ? 'bg-white border border-amber-300' : 'bg-gray-50 hover:bg-gray-100'
      }`}
    >
      <code className="block text-left whitespace-pre-wrap break-all">{text}</code>
    </pre>
    <button
      onClick={() => onCopy(text)}
      className="absolute top-2 right-2 inline-flex items-center gap-1 px-3 py-1 bg-blue-600 text-white text-xs rounded hover:bg-blue-700 transition-colors"
    >
      <Copy className="w-3 h-3" />
      복사
    </button>
  </div>
);

export const McpConnection: React.FC = () => {
  const [tokens, setTokens] = useState<McpToken[] | null>(null);
  const [listError, setListError] = useState('');
  const [issued, setIssued] = useState<IssuedMcpToken | null>(null);
  const [name, setName] = useState('');
  const [days, setDays] = useState<McpExpiresInDays>(30);
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState('');
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const [toast, setToast] = useState('');

  const endpoint = mcpEndpointUrl();
  const command = `claude mcp add --transport http klicklab ${endpoint} --header "Authorization: Bearer ${
    issued ? issued.token : TOKEN_PLACEHOLDER
  }"`;

  const load = useCallback(async () => {
    try {
      setTokens(await listMcpTokens());
      setListError('');
    } catch (e) {
      setListError(mcpErrorMessage(e, '토큰 목록을 불러오지 못했습니다.'));
      setTokens((prev) => prev ?? []);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setToast('클립보드에 복사되었습니다!');
    } catch {
      setToast('복사에 실패했습니다.');
    }
  };

  const handleIssue = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setFormError('이름을 입력해 주세요.');
      return;
    }
    setSubmitting(true);
    setFormError('');
    setIssued(null); // 발급이 실패해도 이전 토큰이 새로 발급된 것처럼 보이지 않게 한다
    try {
      setIssued(await createMcpToken(trimmed, days));
      setName('');
      await load();
    } catch (err) {
      setFormError(mcpErrorMessage(err, '토큰을 발급하지 못했습니다.'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleRevoke = async (id: string) => {
    try {
      await revokeMcpToken(id);
      if (issued?.id === id) setIssued(null);
      setConfirmId(null);
      setToast('토큰이 폐기되었습니다.');
      await load();
    } catch (err) {
      setConfirmId(null);
      setListError(mcpErrorMessage(err, '토큰을 폐기하지 못했습니다.'));
    }
  };

  return (
    <div className="custom-card">
      <div className="flex items-center gap-2 mb-4">
        <Plug className="w-5 h-5 text-gray-600" />
        <h2 className="text-lg font-semibold text-gray-900">MCP 연결</h2>
      </div>

      <div className="grid grid-cols-2 gap-6">
        {/* 연결 정보 */}
        <div className="space-y-3 min-w-0">
          <div>
            <div className="text-sm font-medium text-gray-900 mb-1">엔드포인트</div>
            <CopyBox text={endpoint} onCopy={copy} />
          </div>
          <div>
            <div className="text-sm font-medium text-gray-900 mb-1">Claude Code</div>
            <CopyBox text={command} onCopy={copy} />
          </div>
        </div>

        {/* 토큰 발급 */}
        <div className="space-y-3 min-w-0">
          <form onSubmit={handleIssue} className="flex items-end gap-2">
            <label className="flex-1 min-w-0">
              <span className="block text-sm font-medium text-gray-900 mb-1">토큰 이름</span>
              <input
                type="text"
                value={name}
                maxLength={100}
                onChange={(e) => setName(e.target.value)}
                placeholder="예: 내 노트북"
                className="border border-gray-300 rounded px-3 py-2 w-full text-sm"
              />
            </label>
            <label>
              <span className="block text-sm font-medium text-gray-900 mb-1">만료</span>
              <select
                value={days}
                onChange={(e) => setDays(Number(e.target.value) as McpExpiresInDays)}
                className="border border-gray-300 rounded px-3 py-2 text-sm bg-white"
              >
                {EXPIRY_OPTIONS.map((d) => (
                  <option key={d} value={d}>
                    {d}일
                  </option>
                ))}
              </select>
            </label>
            <button
              type="submit"
              disabled={submitting}
              className="inline-flex items-center gap-1 px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 disabled:opacity-50 transition-colors"
            >
              <KeyRound className="w-4 h-4" />
              발급
            </button>
          </form>
          {formError && <div role="alert" className="text-red-500 text-sm">{formError}</div>}

          {issued && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 space-y-2">
              <div className="flex items-start justify-between gap-2">
                <div className="text-sm font-medium text-amber-900">
                  {issued.name} · 이 화면을 벗어나면 다시 볼 수 없습니다
                </div>
                <button
                  onClick={() => setIssued(null)}
                  aria-label="닫기"
                  className="text-amber-700 hover:text-amber-900"
                >
                  <X className="w-4 h-4" />
                </button>
              </div>
              <CopyBox text={issued.token} onCopy={copy} tone="amber" />
            </div>
          )}
        </div>
      </div>

      {/* 토큰 목록 */}
      <div className="mt-6 overflow-x-auto">
        {listError && <div role="alert" className="text-red-500 text-sm mb-2">{listError}</div>}
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-200">
              <th className="text-left py-3 px-4 font-medium text-gray-900">이름</th>
              <th className="text-left py-3 px-4 font-medium text-gray-900">토큰</th>
              <th className="text-center py-3 px-4 font-medium text-gray-900">만료일</th>
              <th className="text-center py-3 px-4 font-medium text-gray-900">마지막 사용</th>
              <th className="text-center py-3 px-4 font-medium text-gray-900">상태</th>
              <th className="text-center py-3 px-4 font-medium text-gray-900">액션</th>
            </tr>
          </thead>
          <tbody>
            {tokens && tokens.length === 0 && (
              <tr>
                <td colSpan={6} className="py-6 text-center text-gray-400">
                  발급한 토큰이 없습니다
                </td>
              </tr>
            )}
            {tokens?.map((t) => {
              const status = statusOf(t);
              const dim = status !== 'active';
              return (
                <tr
                  key={t.id}
                  className={`border-b border-gray-100 ${dim ? 'bg-gray-50 text-gray-400' : 'text-gray-700'}`}
                >
                  <td className={`py-3 px-4 font-medium ${status === 'revoked' ? 'line-through' : ''}`}>{t.name}</td>
                  <td className="py-3 px-4 font-mono">klk_{t.tokenPrefix}…</td>
                  <td className="py-3 px-4 text-center">{dayjs(t.expiresAt).format('YYYY-MM-DD')}</td>
                  <td className="py-3 px-4 text-center">{fmt(t.lastUsedAt)}</td>
                  <td className="py-3 px-4 text-center">
                    <span className={`px-2 py-1 text-xs rounded-full ${STATUS_STYLE[status]}`}>
                      {STATUS_LABEL[status]}
                    </span>
                  </td>
                  <td className="py-3 px-4 text-center whitespace-nowrap">
                    {status === 'revoked' ? null : confirmId === t.id ? (
                      <>
                        <button
                          onClick={() => handleRevoke(t.id)}
                          aria-label="폐기 확인"
                          className="px-2 py-1 bg-red-600 text-white rounded hover:bg-red-700 mr-1"
                        >
                          <Check className="w-4 h-4" />
                        </button>
                        <button
                          onClick={() => setConfirmId(null)}
                          aria-label="취소"
                          className="px-2 py-1 bg-gray-300 text-gray-800 rounded hover:bg-gray-400"
                        >
                          <X className="w-4 h-4" />
                        </button>
                      </>
                    ) : (
                      <button
                        onClick={() => setConfirmId(t.id)}
                        className="inline-flex items-center gap-1 text-red-600 hover:text-red-800 text-sm"
                      >
                        <Trash2 className="w-4 h-4" />
                        폐기
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {toast && <Toast message={toast} onClose={() => setToast('')} />}
    </div>
  );
};
