import test from 'node:test';
import assert from 'node:assert/strict';
import {copyMaster} from '../scripts/cua_copy.mjs';

function fixture() {
  const master = '母版01';
  const target = '0101-123';
  const cards = [{title: master, point: [10, 20]}];
  const phases = [];
  let field;
  let selected;
  const app = {
    getAXState: async () => '1 复制, Secondary Actions\n2 重命名, Secondary Actions',
    async click(point) {
      if (Array.isArray(point)) selected = cards.find(card => card.point === point);
      if (point === 1) cards.push({title: selected.title + '-副本', point: [60, 20]});
      if (point === 2) field = selected.title;
    },
    async paste(value) { field = value; },
    async pressKey(key) { if (key === 'Return') selected.title = field; }
  };
  const options = {master, target, app, inspectHome: async () => [...cards],
    renameField: async () => field, save: async record => phases.push(record.phase)};
  return {options, cards, phases};
}

test('copy and rename once, preserve master and reject duplicate invocation', async () => {
  const {options, cards, phases} = fixture();
  await copyMaster(options);
  assert.deepEqual(phases, ['copy_pending', 'rename_pending', 'copy_verified']);
  assert.deepEqual(cards.map(card => card.title), [options.master, options.target]);
  await assert.rejects(copyMaster(options), /existing order/);
  assert.equal(cards.length, 2);
});

test('wrong rename focus stops before pasting', async () => {
  const {options, phases} = fixture();
  options.renameField = async () => options.master;
  options.app.paste = async () => assert.fail('Unexpected paste');
  await assert.rejects(copyMaster(options), /Wrong rename/);
  assert.equal(phases.at(-1), 'rename_pending');
});
