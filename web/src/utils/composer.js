/** 输入法/修饰键安全的发送判定：仅裸 Enter 发送。
 *  Shift/Ctrl/Cmd/Alt+Enter 与 IME 组合态（isComposing / keyCode 229）一律不发送。 */
export function isSendKey(e) {
  return !!e && e.key === 'Enter'
    && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey
    && !e.isComposing && e.keyCode !== 229
}
