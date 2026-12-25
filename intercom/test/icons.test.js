'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

const html = readFileSync(join(__dirname, '../web/index.html'), 'utf8');
const css = readFileSync(join(__dirname, '../web/style.css'), 'utf8');
const config = readFileSync(join(__dirname, '../config.yaml'), 'utf8');

test('the icon sprite defines ten 24px symbols and every use references a local symbol', () => {
  const expected = [
    'i-bell', 'i-cctv', 'i-close', 'i-hangup', 'i-mic', 'i-mic-off',
    'i-phone', 'i-play', 'i-volume', 'i-volume-off'
  ];
  const sprite = html.match(/<svg hidden aria-hidden="true">([\s\S]*?)<\/svg>/);
  assert.ok(sprite, 'the sprite must be hidden');
  const symbols = [...sprite[1].matchAll(/<symbol\b([^>]*)>([\s\S]*?)<\/symbol>/g)];
  const ids = symbols.map(([, attributes, shapes]) => {
    const id = attributes.match(/\bid="([^"]+)"/)?.[1];
    assert.ok(id, 'each symbol must have an ID');
    assert.match(attributes, /\bviewBox="0 0 24 24"/, id);
    assert.match(shapes, /<(?:path|polygon|rect)\b/, id);
    return id;
  });
  assert.deepEqual(ids.sort(), expected);

  const uses = [...html.matchAll(/<use\b[^>]*>/g)];
  const references = uses.map(([tag]) => {
    const reference = tag.match(/\bhref="#([^"]+)"/)?.[1];
    assert.ok(reference, 'each use must point to a same-document symbol');
    return reference;
  });
  assert.deepEqual([...new Set(references)].sort(), expected);
});

test('icon buttons retain accessible names and the intended icon for each state', () => {
  const controls = [
    ['view', /ライブ表示/, [['i-play']]],
    ['close', /aria-label="ライブ表示を閉じる"/, [['i-close']]],
    ['speaker', /aria-label="スピーカーをミュート"/, [['i-volume', 'on'], ['i-volume-off', 'off']]],
    ['talk', /通話開始/, [['i-phone', 'on'], ['i-hangup', 'off']]],
    ['mic', /aria-label="マイクをミュート"/, [['i-mic', 'on'], ['i-mic-off', 'off']]]
  ];
  const buttons = [...html.matchAll(/<button\b[^>]*\bid="([^"]+)"[^>]*>[\s\S]*?<\/button>/g)];
  for (const [id, label, states] of controls) {
    const [button] = buttons.find(([, buttonId]) => buttonId === id) ?? [];
    assert.ok(button, `${id} button is present`);
    assert.match(button, label);
    const icons = [...button.matchAll(/<svg\b([^>]*)><use href="#([^"]+)"\s*\/>/g)];
    assert.deepEqual(icons.map(([, attributes, icon]) => {
      assert.match(attributes, /\baria-hidden="true"/);
      return [icon, attributes.match(/\bclass="([^"]+)"/)?.[1]].filter(Boolean);
    }), states);
  }
});

test('outline icons inherit their stroke color without filling the shapes', () => {
  const rule = css.match(/^svg\s*\{([^}]+)\}/m);
  assert.ok(rule, 'SVGs have a shared style');
  assert.match(rule[1], /\bfill:\s*none\s*;/);
  assert.match(rule[1], /\bstroke:\s*currentColor\s*;/);
});

test('the page uses the add-on version for both asset URLs', () => {
  const version = config.match(/^version: "([^"]+)"$/m)?.[1];
  assert.ok(version, 'the add-on config declares a version');
  for (const [asset, attribute] of [['style.css', 'href'], ['app.js', 'src']]) {
    assert.ok(html.includes(`${attribute}="./${asset}?v=${version}"`), asset);
  }
});
