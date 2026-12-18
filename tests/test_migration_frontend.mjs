import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';

globalThis.HTMLElement = class {};
const source = await readFile(new URL('../custom_components/xsense/frontend/migration-panel.js', import.meta.url), 'utf8');
const {exportData, errorText, readRequest} = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);

test('upstream panel ships no importer or restore path', () => {
  assert.doesNotMatch(source, /Restore backup|Check import|applyPlan|config\/automation\/config|method:\s*["']POST/);
  assert.doesNotMatch(source, /async apply\s*\(/);
});

test('export requests one complete private backup without reading entity registries', async () => {
  let reads = 0;
  const hass = {
    states: Object.fromEntries(Array.from({length: 400}, (_, index) => [`automation.${index}`, {}])),
    callWS: () => assert.fail('export must not read all registry entries'),
    callApi: async (method, path) => {
      reads += 1;
      assert.equal(method, 'GET');
      assert.equal(path, 'xsense/migration?entry_id=account%2F1');
      return {
        format: 'xsense-migration',
        version: 2,
        devices: [{id: 'device'}],
        entities: [{id: 'entity', entity_id: 'sensor.entry'}],
        automations: [{id: 'disabled'}],
        yaml_automations: [{alias: 'Package', entity_id: 'sensor.entry'}],
      };
    },
  };
  const backup = await exportData(hass, 'account/1');
  assert.equal(backup.automations[0].id, 'disabled');
  assert.equal(backup.version, 2);
  assert.deepEqual(backup.yaml_automations, [{alias: 'Package', entity_id: 'sensor.entry'}]);
  assert.ok(backup.created_at);
  assert.equal(reads, 1);
});

test('unreadable Home Assistant errors retain the useful message', async () => {
  const failure = {status_code: 404, body: {message: 'Resource not found'}};
  assert.equal(errorText(failure), 'Resource not found');
  assert.equal(errorText({code: 'not_found', message: 'Entity not found'}), 'Entity not found');
  await assert.rejects(exportData({callApi: async () => {throw failure;}}, 'account'),
    /Reading X-Sense backup: Resource not found/);
  assert.doesNotMatch(errorText({}), /object Object/);
});

test('stalled request times out and incomplete export is refused', async () => {
  await assert.rejects(readRequest(() => new Promise(() => {}), 'Reading backup', 5), /timed out/);
  await assert.rejects(exportData({callApi: async () => ({format: 'xsense-migration', devices: [], entities: []})}, 'a'),
    /incomplete backup/);
});
