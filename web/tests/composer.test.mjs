import test from 'node:test'
import assert from 'node:assert/strict'

import { isSendKey } from '../src/utils/composer.js'

function ev(over = {}) {
  return { key: 'Enter', shiftKey: false, ctrlKey: false, metaKey: false, altKey: false,
    isComposing: false, keyCode: 13, ...over }
}

test('Enter 发送', () => {
  assert.equal(isSendKey(ev()), true)
})

test('Shift/Ctrl/Meta/Alt+Enter 不发送（换行）', () => {
  for (const k of ['shiftKey', 'ctrlKey', 'metaKey', 'altKey']) {
    assert.equal(isSendKey(ev({ [k]: true })), false, k)
  }
})

test('IME 组合态不发送', () => {
  assert.equal(isSendKey(ev({ isComposing: true })), false)
  assert.equal(isSendKey(ev({ keyCode: 229 })), false)
})

test('非 Enter 不发送', () => {
  assert.equal(isSendKey(ev({ key: 'a' })), false)
  assert.equal(isSendKey(null), false)
})
