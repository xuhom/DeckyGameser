// Run with Node 24: node --test src/steam.test.mjs
import assert from 'node:assert/strict';
import { afterEach, test } from 'node:test';
import { configureShortcut, createShortcut, removeShortcut } from './steam.ts';

const id = 0x80000001;
const job = {
  name: 'Installed Game', executable: `/home/deck/Games/gameser-${'a'.repeat(32)}/My Game.EXE`,
  steam_app_id: id, proton: 'auto', input_mode: 'auto', genre: '',
};

function steam(apps = {}, allApps = [{ appid: id, app_type: 1073741824 }]) {
  globalThis.window = {
    SteamClient: { Apps: apps },
    appStore: { m_bIsInitialized: true, m_mapApps: new Map(allApps.map(app => [app.appid, app])),
      GetAppOverviewByAppID: (appId) => allApps.find((app) => app.appid === appId) },
  };
}

afterEach(() => { delete globalThis.window; });

test('writes launch options as one literal string after registration and skips blanks', async () => {
  const calls = [];
  const options = 'LANG=zh_CN.UTF-8 %command% -profile "My Game"';
  steam({ SetShortcutName() {}, SetShortcutExe() {}, SetShortcutStartDir() {}, SpecifyCompatTool() {},
    SetShortcutLaunchOptions(...args) { calls.push(args); } });
  for (const launch_options of [options, '   ', undefined]) {
    await configureShortcut({...job, launch_options}, async () => []);
  }
  assert.deepEqual(calls, [[id, options]]);
  window.SteamClient.Apps.SetShortcutLaunchOptions = () => false;
  await assert.rejects(configureShortcut({...job, launch_options: options}, async () => []), /launch options/);
});

test('creates with a raw absolute path and returns a uint32 AppID', async () => {
  steam({ AddShortcut(...args) {
    assert.equal(this, window.SteamClient.Apps);
    assert.deepEqual(args, [job.name, `"${job.executable}"`, '', '']);
    return Promise.resolve(id | 0);
  } });
  assert.equal(await createShortcut(job), id);
});

test('quotes executable paths containing spaces for Steam', async () => {
  const spaced = { ...job, executable: `/home/deck/Games/gameser-${'b'.repeat(32)}/My Game/My Game.EXE` };
  steam({ AddShortcut(...args) {
    assert.deepEqual(args, [spaced.name, `"${spaced.executable}"`, '', '']);
    return id;
  } });
  assert.equal(await createShortcut(spaced), id);
});

test('accepts date-sequence job ids in executable paths', async () => {
  const dated = { ...job, executable: '/home/deck/Games/gameser-20270102-3/Game.EXE' };
  steam({ AddShortcut(...args) {
    assert.deepEqual(args, [dated.name, dated.executable, '', '']);
    return id;
  } });
  assert.equal(await createShortcut(dated), id);
});

test('recovers exact owned executable despite the default basename title', async () => {
  let unregistered = false;
  steam({ RegisterForAppDetails(appId, callback) {
    assert.equal(appId, id);
    callback({ strShortcutExe: `"${job.executable}"` });
    return { unregister() { unregistered = true; } };
  } }, [{ appid: id, display_name: 'My Game.EXE', BIsShortcut: () => true }]);
  assert.equal(await createShortcut(job, true), id);
  assert.equal(unregistered, true);
});

test('never re-adds when recovery cannot prove the shortcut absent', async () => {
  steam({ AddShortcut() { assert.fail('must not create again'); } });
  await assert.rejects(createShortcut(job, true), /Steam Library/);
});

test('creates after recovery proves the target is absent from initialized inventory', async () => {
  steam({ AddShortcut: () => id, RegisterForAppDetails(_, callback) {
    callback({ strShortcutExe: '/usr/bin/another-game' });
    return { unregister() {} };
  } });
  assert.equal(await createShortcut(job, true), id);
});

test('refuses to recover duplicate matches', async () => {
  steam({ AddShortcut() { assert.fail('must not create again'); }, RegisterForAppDetails(_, callback) {
    callback({ strShortcutExe: job.executable });
    return { unregister() {} };
  } }, [id, id + 1].map(appid => ({ appid, app_type: 1073741824 })));
  await assert.rejects(createShortcut(job, true), /multiple shortcuts/);
});

test('reapplies the target fields, defaults Windows to Proton and writes all four artwork slots', async () => {
  const writes = [];
  steam(Object.fromEntries([
    'SetShortcutName', 'SetShortcutExe', 'SetShortcutStartDir', 'SpecifyCompatTool', 'SetCustomArtworkForApp',
  ].map((method) => [method, (...args) => writes.push([method, ...args])])));
  const assets = [0, 1, 2, 3].map((type) => ({ type, data: 'YWJj', extension: '.PNG' }));
  assert.deepEqual(await configureShortcut(job, async () => assets), []);
  assert.deepEqual(writes, [
    ['SetShortcutName', id, job.name], ['SetShortcutExe', id, `"${job.executable}"`],
    ['SetShortcutStartDir', id, `${job.executable.slice(0, job.executable.lastIndexOf('/'))}/`],
    ['SpecifyCompatTool', id, 'GE-Proton11-9-x86_64'],
    ...assets.map(({ data, type }) => ['SetCustomArtworkForApp', id, data, 'png', type]),
  ]);
});

test('explicit no-Proton clears the forced tool and unavailable controller gives a manual warning', async () => {
  steam({ SetShortcutName() {}, SetShortcutExe() {}, SetShortcutStartDir() {}, SpecifyCompatTool(...args) {
    assert.deepEqual(args, [id, '']);
  } });
  const warnings = await configureShortcut({ ...job, proton: 'none', input_mode: 'keyboard' }, async () => []);
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /Controller Layout/);
});

test('essential configuration failures reject so the frontend can retry the saved AppID', async () => {
  steam({ SetShortcutName() {}, SetShortcutExe: () => false });
  await assert.rejects(configureShortcut(job, async () => assert.fail('skip artwork')), /shortcut target/);
});

test('removes by uint32 AppID and propagates native failures', async () => {
  steam({ RemoveShortcut(appId) { assert.equal(appId, id); return false; } });
  await assert.rejects(removeShortcut(id), /RemoveShortcut/);
});

test('removal waits for inventory confirmation and is idempotent after removal', async () => {
  const inventory = [{ appid: id, app_type: 1073741824 }];
  let calls = 0;
  steam({ RemoveShortcut(appId) {
    assert.equal(appId, id);
    calls++;
    inventory.pop();
    window.appStore.m_mapApps.delete(appId);
  } }, inventory);
  await removeShortcut(id);
  await removeShortcut(id);
  assert.equal(calls, 1);
});

test('auto gamepad genre uses the real controller index and verifies the selected layout', async () => {
  const url = 'template://controller_neptune_gamepad_fps.vdf';
  let selected = false;
  steam({ SetShortcutName() {}, SetShortcutExe() {}, SetShortcutStartDir() {}, SpecifyCompatTool() {} });
  window.ControllerStore = { m_controllerList: [{ nControllerIndex: 15, eControllerType: 4 }, { nControllerIndex: 0, eControllerType: 1 }] };
  window.SteamClient.Input = {
    GetConfigForAppAndController(...args) {
      assert.deepEqual(args, [id, 15]);
      return { URL: url, bSelected: selected };
    },
    SetSelectedConfigForApp(...args) {
      assert.deepEqual(args, [id, 15, url, false, 1]);
      selected = true;
    },
  };
  assert.deepEqual(await configureShortcut({ ...job, genre: 'Racing' }, async () => []), []);
  assert.equal(selected, true);
});
