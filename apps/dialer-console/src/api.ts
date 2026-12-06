export type CallScript = { greeting: string; systemPrompt: string; voice?: string };

type CallCredentials = { roomName: string; token: string; livekitUrl: string };

export async function requestCall(script: CallScript, signal: AbortSignal): Promise<CallCredentials> {
  const greeting = script.greeting.trim();
  const systemPrompt = script.systemPrompt.trim();
  const voice = script.voice?.trim();
  let response: Response;

  try {
    response = await fetch('/api/calls/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        greeting: greeting || undefined,
        systemPrompt: systemPrompt || undefined,
        voice: voice || undefined,
      }),
      signal,
    });
  } catch {
    throw new Error('无法连接通话控制服务，请确认 call-control 已启动。');
  }

  if (response.status === 400) {
    throw new Error('话术或音色配置有误。开场问候语最多 500 个字符，音色标识最多 128 个字符，系统提示词最多 65,535 个 UTF-8 字节。');
  }
  if (response.status === 502 && response.headers.get('Content-Type')?.includes('application/problem+json')) {
    throw new Error('通话控制服务无法创建房间，请检查 LiveKit 服务。');
  }
  if (!response.ok) {
    throw new Error(`通话控制服务请求失败（HTTP ${response.status}），请确认 call-control 已启动并检查服务日志。`);
  }

  const payload: unknown = await response.json().catch(() => null);
  if (!isCallCredentials(payload)) {
    throw new Error('通话控制服务返回的房间凭证不完整或无效。');
  }
  return payload;
}

function isCallCredentials(payload: unknown): payload is CallCredentials {
  return !!payload && typeof payload === 'object'
    && 'roomName' in payload && typeof payload.roomName === 'string' && !!payload.roomName.trim()
    && 'token' in payload && typeof payload.token === 'string' && !!payload.token.trim()
    && 'livekitUrl' in payload && typeof payload.livekitUrl === 'string'
    && validLiveKitUrl(payload.livekitUrl);
}

function validLiveKitUrl(value: string) {
  try {
    return /^(wss?|https?):$/.test(new URL(value).protocol);
  } catch {
    return false;
  }
}
