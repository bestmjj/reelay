import { test, expect } from '@playwright/test';

const ROOT = 'http://127.0.0.1:28080';

test('pending Reelay task lets user choose only the DoVi shared-folder version', async ({ page }) => {
  const setup = await page.request.post(`${ROOT}/api/auth/setup`, {
    data: { password: 'reelay-e2e-password-123' },
  });
  if (!setup.ok()) {
    const login = await page.request.post(`${ROOT}/api/auth/login`, {
      data: { password: 'reelay-e2e-password-123' },
    });
    expect(login.ok()).toBeTruthy();
  }
  let selected: string | null = null;
  let submitted: { folder_id: string; remember: boolean } | null = null;
  let saveRequests = 0;
  const parsed = {
    is_media: true, is_ad: false, title: '小城良方', media_type: 'tv',
    year: 2026, season: 1, episodes: [14], resolution: '2160p',
    reason: '更新至14集', raw_fields: {}, confidence: 1,
  };
  const item = {
    task_id: 'mock-version-1', state: 'pending_approval', source: '@shareAliyun',
    created_at: Date.now() / 1000, updated_at: Date.now() / 1000,
    title: '小城良方', year: 2026, media_type: 'tv', season: 1, episodes: [14],
    resolution: '2160p', reason: '更新至14集', size: null, error: null,
    confidence: 1, confidence_caps: [], fallback: false, tmdb_matched: true,
    poster_path: null, save_dir_alias: null, auto_dir: '动漫/国产动漫', auto_path: null,
    episode_pairs: null, share: null, preview: '更新至14集', storage_phase: null,
    has_landed: false, organize_error: null, organize_conflict: null,
    transfer_partial: null, release: null, release_tags: [], version: null,
    subscribed: false, advice: null, actions: ['approve', 'reject', 'choose_share_folder'],
  };
  const folders = [
    { folder_id: 'hdr-folder', path: 'Season 1 (HDR.Vivid)', count: 14, unrecognized: 0,
      episodes: Array.from({ length: 14 }, (_, i) => [1, i + 1]) },
    { folder_id: 'dovi-folder', path: 'Season 1 (DoVi)', count: 14, unrecognized: 0,
      episodes: Array.from({ length: 14 }, (_, i) => [1, i + 1]) },
  ];
  const preview = () => ({
    folders, selected_folder_id: selected, saved_preference: Boolean(selected), provider: 'aliyun',
  });
  await page.route('**/api/inbox?*', async (route) => {
    const state = new URL(route.request().url()).searchParams.get('state');
    await route.fulfill({ json: {
      items: state === 'pending_approval' ? [item] : [],
      save_dirs: ['默认'], save_dir_paths: { 默认: '/云盘/影视' },
    } });
  });
  await page.route('**/api/tasks/mock-version-1', async (route) => {
    await route.fulfill({ json: {
      ...item,
      context: {
        task_id: item.task_id, state: item.state,
        raw: { source: '@shareAliyun', msg_id: '123', text: '小城良方 更新至14集',
          urls: [], received_at: 0, extra: {} },
        parsed, decision: 'ask', save_dir_alias: null, save_dir_cid: null,
        result: null, source_rule: { storage: 'aliyun' }, trail: [], 
        meta: selected ? { share_selection: { folder_id: selected, path: 'Season 1 (DoVi)' } } : {},
      },
    } });
  });
  await page.route('**/api/tasks/mock-version-1/share-folders', async (route) => {
    await route.fulfill({ json: preview() });
  });
  await page.route('**/api/tasks/mock-version-1/share-folder', async (route) => {
    submitted = route.request().postDataJSON();
    selected = submitted?.folder_id ?? null;
    await route.fulfill({ json: preview() });
  });
  await page.route('**/api/tasks/mock-version-1/approve', async (route) => {
    saveRequests++;
    await route.fulfill({ json: { ok: true } });
  });

  await page.goto(`${ROOT}/inbox`);
  await page.getByRole('button', { name: '查看 小城良方 详情' }).click();
  await expect(page.getByText('选择分享版本', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: '读取分享文件夹' }).click();
  await expect(page.getByRole('combobox', { name: '分享版本' })).toBeVisible();
  await page.getByRole('combobox', { name: '分享版本' }).selectOption('dovi-folder');
  await page.getByRole('button', { name: '确认这个版本' }).click();
  await expect.poll(() => submitted).toEqual({ folder_id: 'dovi-folder', remember: true });
  await expect(page.getByText(/已选择：Season 1 \(DoVi\)/)).toBeVisible();
  expect(saveRequests).toBe(0);
});

test('a pending task can replace its official Aliyun folder URL without silently copying old files', async ({ page }) => {
  const setup = await page.request.post(`${ROOT}/api/auth/setup`, {
    data: { password: 'reelay-e2e-password-123' },
  });
  if (!setup.ok()) {
    const login = await page.request.post(`${ROOT}/api/auth/login`, {
      data: { password: 'reelay-e2e-password-123' },
    });
    expect(login.ok()).toBeTruthy();
  }
  const oldUrl = 'https://www.alipan.com/s/OLD01234';
  const folderId = '6870a0b150519338ad3a4a52a1f661cbfdca33ae';
  const newUrl = `https://www.alipan.com/s/XGgtt1TJ8gd/folder/${folderId}`;
  const now = Date.now() / 1000;
  let updated = false;
  let urlSubmissions = 0;
  let copyRequests = 0;
  const taskId = 'mock-url-change';
  const parsed = {
    is_media: true, is_ad: false, title: '李熊猫', media_type: 'anime',
    year: 2026, season: 1, episodes: [18], resolution: '2160p',
    reason: '更新至18集', confidence: 1, share_code: 'OLD01234',
    raw_fields: { share_provider: 'aliyun' },
  };
  const item = {
    task_id: taskId, state: 'pending_approval', source: '@shareAliyun',
    created_at: now, updated_at: now, title: '李熊猫',
    year: 2026, media_type: 'anime', season: 1, episodes: [18],
    resolution: '2160p', reason: '更新至18集', size: null, error: null,
    confidence: 1, confidence_caps: [], fallback: false, tmdb_matched: true,
    poster_path: null, save_dir_alias: null, auto_dir: '动漫/国产动漫',
    auto_path: null, episode_pairs: null, share: null,
    preview: '更新至18集', storage_phase: null, has_landed: false,
    organize_error: null, organize_conflict: null, transfer_partial: null,
    release: null, release_tags: [], version: null, subscribed: false,
    advice: null, actions: ['approve', 'reject', 'replace_share_url', 'choose_share_folder'],
  };
  function taskDetail() {
    return {
      ...item,
      context: {
        task_id: taskId, state: 'pending_approval',
        raw: { source: '@shareAliyun', msg_id: 'e18', text: `李熊猫 E18 ${updated ? newUrl : oldUrl}`,
          urls: [updated ? newUrl : oldUrl], received_at: now, extra: {} },
        parsed: { ...parsed, share_code: updated ? 'XGgtt1TJ8gd' : 'OLD01234' },
        decision: 'ask', save_dir_alias: null, save_dir_cid: null,
        result: null, source_rule: { storage: 'aliyun', episodes_from: 'message' },
        trail: [], meta: updated ? {
          share_selection: { url_folder_id: folderId },
          task: { source_url_override: {
            url: newUrl, folder_id: folderId, previous_share_code: 'OLD01234',
          } },
        } : {},
      },
    };
  }
  await page.route('**/api/inbox?*', async (route) => {
    const state = new URL(route.request().url()).searchParams.get('state');
    await route.fulfill({ json: {
      items: state === 'pending_approval' ? [item] : [],
      save_dirs: ['默认'], save_dir_paths: { 默认: '/云盘/影视' },
    } });
  });
  await page.route(`**/api/tasks/${taskId}`, async (route) => {
    await route.fulfill({ json: taskDetail() });
  });
  await page.route(`**/api/tasks/${taskId}/replace-share-url`, async (route) => {
    expect(route.request().postDataJSON()).toEqual({ url: newUrl });
    urlSubmissions++;
    updated = true;
    await route.fulfill({ json: taskDetail() });
  });
  await page.route(`**/api/tasks/${taskId}/share-folders`, async (route) => {
    await route.fulfill({ json: {
      folders: [{ folder_id: folderId, path: 'Season 01',
                  count: 18, unrecognized: 0, episodes: [[1, 18]] }],
      files: [], selected_file_id: null, selected_folder_id: folderId,
      saved_preference: false, provider: 'aliyun',
    } });
  });
  await page.route(`**/api/tasks/${taskId}/approve`, async (route) => {
    copyRequests++;
    await route.fulfill({ json: { ok: true } });
  });
  page.on('dialog', async (dialog) => { await dialog.accept(); });
  await page.goto(`${ROOT}/inbox`);
  await page.getByRole('button', { name: '查看 李熊猫 详情' }).click();
  await expect(page.getByText('更换阿里云盘分享地址（仅本任务）')).toBeVisible();
  await page.getByRole('textbox', { name: '新的阿里云盘分享地址' }).fill(newUrl);
  await page.getByRole('button', { name: '保存新地址' }).click();
  await expect(page.getByText(/链接指定文件夹 6870a0b1/)).toBeVisible();
  await expect(page.getByText(/暂时无法提交：新分享地址带/)).toBeVisible();
  await page.getByRole('button', { name: '读取分享文件夹' }).click();
  await expect(page.getByRole('combobox', { name: '分享版本' })).toHaveValue(folderId);
  expect(urlSubmissions).toBe(1);
  expect(copyRequests).toBe(0);
});
