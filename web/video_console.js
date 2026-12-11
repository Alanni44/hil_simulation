(function () {
  'use strict';
  var asset = null;
  var select = document.getElementById('assetSelect');
  var message = document.getElementById('message');
  var frameInput = document.getElementById('frameIndex');
  var activeRun = null;
  var activeFieldRun = null;
  var activeTargetRun = null;
  var activeGazeboRun = null;
  var activeGazeboPose = null;
  var activeSshFileRun = null;
  var currentTarget = null;
  var policySaving = false;
  var views = {resources: '视频资源', annotations: '帧预览与 SEI 标注', policies: '注入策略',
    simulation: '文件视频注入与自检', algorithm: '模型与算法联调', target: '模型端视频接收', sshfile: '文件与模型跨机联调', gazebo: 'Gazebo 虚拟相机注入', field: '串口草案联调', reports: '运行报告追溯', hardware: '本机接口状态'};

  function showView(name) {
    if (!Object.prototype.hasOwnProperty.call(views, name)) { name = 'resources'; }
    document.querySelectorAll('[data-view]').forEach(function (card) { card.hidden = card.dataset.view !== name; });
    document.querySelectorAll('[data-nav]').forEach(function (button) {
      var active = button.dataset.nav === name;
      button.classList.toggle('active', active);
      if (active) { button.setAttribute('aria-current', 'page'); } else { button.removeAttribute('aria-current'); }
    });
    document.getElementById('viewTitle').textContent = views[name];
  }
  document.querySelectorAll('[data-nav]').forEach(function (button) {
    button.addEventListener('click', function () { window.location.hash = this.dataset.nav; });
  });
  window.addEventListener('hashchange', function () { showView(window.location.hash.slice(1)); });
  showView(window.location.hash.slice(1));

  async function api(path, data) {
    var response = await fetch(path, data === undefined ? {} : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data)
    });
    var result = await response.json();
    if (!response.ok) { throw new Error(result.error || '请求失败'); }
    return result;
  }
  function notify(text) { message.textContent = text; }
  function requireAsset() { if (!asset) { throw new Error('请先选择视频资源'); } return asset; }
  function values(form) { return new FormData(form); }
  function list(id, lines) {
    var target = document.getElementById(id);
    target.replaceChildren();
    lines.forEach(function (line) { var item = document.createElement('li'); item.textContent = line; target.appendChild(item); });
  }
  document.getElementById('refreshHardware').addEventListener('click', async function () {
    var summary = document.getElementById('hardwareSummary');
    summary.textContent = '正在读取本机信息……';
    try {
      var report = await api('/api/video/target-preflight');
      summary.textContent = '系统：' + (report.os_release.PRETTY_NAME || '未知') + '；架构：' + report.machine +
        '；基础软件检查：' + report.basic_status + '。不代表硬件验收。';
      list('hardwareNetworks', report.network_interface_details.map(function (item) {
        return item.name + ' · 状态 ' + (item.operstate || '未知') + ' · 载波 ' + (item.carrier || '未知') +
          ' · 速率 ' + (Number(item.speed_mbps) > 0 ? item.speed_mbps + ' Mb/s' : '未知') + ' · ' + (item.duplex || '未知') + ' · MTU ' + (item.mtu || '未知');
      }));
      list('hardwareSerial', report.pnp_serial_candidates.map(function (item) {
        return item.pnp_device + ' · ' + (item.tty_devices.join(', ') || '无节点') + ' · ID ' + item.ids.join(', ') +
          ' · 驱动 ' + (item.driver || '未知') + ' · ' + (item.resources || '资源未知').replace(/\n/g, '；');
      }));
      document.getElementById('hardwareDetails').textContent = JSON.stringify({pci_devices: report.pci_devices,
        pci_error: report.pci_error, basic_requirements: report.basic_requirements, limits: report.limits}, null, 2);
    } catch (error) { summary.textContent = '读取失败：' + error.message; }
  });
  async function refreshAssets(selected) {
    var previous = selected || select.value;
    var assets = await api('/api/video/assets');
    select.replaceChildren(new Option('请选择视频', ''));
    assets.forEach(function (entry) { select.add(new Option(entry.path, entry.asset_id)); });
    var target = previous && assets.some(function (entry) { return entry.asset_id === previous; })
      ? previous : (assets.length ? assets[0].asset_id : '');
    if (target) { select.value = target; await chooseAsset(); }
  }
  async function refreshAnnotations() {
    var annotations = await api('/api/video/assets/' + encodeURIComponent(requireAsset().sha256) + '/annotations');
    list('annotations', annotations.map(function (a) { return '第 ' + a.frame_index + ' 帧 · ' + a.phase + ' · ' + a.label + ' · ' + JSON.stringify(a.details); }));
  }
  function showFrame() {
    var current = requireAsset();
    var index = Number(frameInput.value);
    if (!Number.isInteger(index) || index < 0 || index >= current.frames.length) { throw new Error('帧号超出视频范围'); }
    document.getElementById('frameInfo').textContent = '第 ' + index + ' 帧 · 相对时间 ' + (current.frames[index].pts_us / 1000000).toFixed(3) + ' 秒';
    document.getElementById('preview').src = '/api/video/assets/' + encodeURIComponent(current.sha256) + '/frames/' + index + '/preview';
  }
  async function chooseAsset() {
    asset = null;
    document.getElementById('preview').removeAttribute('src');
    list('annotations', []);
    if (!select.value) {
      document.getElementById('assetInfo').textContent = '选择视频后可查看帧信息。';
      document.getElementById('selectedAsset').textContent = '当前未选择视频，请先在“视频资源”登记并选择。';
      return;
    }
    asset = await api('/api/video/assets/' + encodeURIComponent(select.value));
    document.getElementById('selectedAsset').textContent = '当前视频：' + asset.path + ' · 资源 ID：' + asset.sha256;
    document.getElementById('assetInfo').textContent = asset.codec.toUpperCase() + ' · ' + asset.width + '×' + asset.height + ' · ' + asset.frames.length + ' 帧 · 平均帧率 ' + (asset.average_frame_rate || '未知') + ' fps · 视频流时长 ' + (asset.duration_us === null ? '未知' : (asset.duration_us / 1000000).toFixed(3) + ' 秒') + ' · ' + asset.sha256;
    document.getElementById('assetInfo').textContent += asset.malware_scan === 'NO_THREAT_FOUND_BY_CLAMAV' ?
      ' · 登记时 ClamAV 未检出威胁（病毒库时效未验证）' : ' · 模块未执行病毒扫描';
    var cadence = asset.source_30fps_step_check;
    document.getElementById('assetInfo').textContent += cadence.status === 'DIFFERENT' ?
      ' · 注意：源帧步号与 30 fps 基线不同，当前未做帧率转换（首个差异：第 ' + cadence.first_mismatch.frame_index + ' 帧）' :
      cadence.status === 'INSUFFICIENT_FRAMES' ? ' · 帧数不足，无法比较 30 fps 基线' : ' · 已有源帧步号与 30 fps 基线一致（不代表实时达标）';
    frameInput.value = 0;
    frameInput.max = asset.frames.length - 1;
    showFrame();
    await refreshAnnotations();
  }
  function bindForm(id, action) {
    document.getElementById(id).addEventListener('submit', async function (event) {
      event.preventDefault();
      try { await action(values(event.currentTarget)); } catch (error) { notify(error.message); }
    });
  }
  [['discoverSshFileDeployment', 'sshFileRunForm'], ['discoverGazeboDeployment', 'gazeboRunForm']].forEach(function (entry) {
    document.getElementById(entry[0]).addEventListener('click', async function () {
      var button = this, form = document.getElementById(entry[1]);
      button.disabled = true;
      try {
        var deployment = await api('/api/video/remote-deployment', {
          ssh_target: form.elements.ssh_target.value.trim(), control_socket: form.elements.control_socket.value.trim()
        });
        form.elements.remote_dir.value = deployment.remote_dir;
        form.elements.remote_python.value = deployment.remote_python;
        notify('已读取注入机正在运行的正式服务路径；请继续核对数据库、网络和试验参数。');
      } catch (error) { notify(error.message); }
      finally { button.disabled = false; }
    });
  });
  bindForm('registerForm', async function (form) {
    notify('正在检查视频，请稍候……');
    var result = await api('/api/video/assets', { path: form.get('path'), operator: form.get('operator') });
    await refreshAssets(result.asset_id);
    notify('视频检查并登记完成。');
  });
  bindForm('ingestForm', async function (form) {
    var status = document.getElementById('ingestStatus');
    status.textContent = '正在执行一站式自动预处理并登记，请稍候……';
    var targetWh = form.get('target_resolution').split('x');
    var payload = {
      source: form.get('source').trim(),
      operator: form.get('operator').trim(),
      source_kind: form.get('source_kind'),
      target_fps: form.get('target_fps'),
      target_width: Number(targetWh[0]),
      target_height: Number(targetWh[1])
    };
    if (form.get('src_fps')) { payload.src_fps = form.get('src_fps'); }
    if (form.get('pixel_format')) { payload.pixel_format = form.get('pixel_format'); }
    if (form.get('src_resolution')) {
      var srcWh = form.get('src_resolution').split('x');
      payload.src_width = Number(srcWh[0]);
      payload.src_height = Number(srcWh[1]);
    }
    var result;
    try {
      result = await api('/api/video/assets/ingest', payload);
    } catch (error) { status.textContent = '一站式导入失败：' + error.message; throw error; }
    await refreshAssets(result.asset_id);
    status.textContent = '已完成预处理并登记：' + result.target_size.join('×') + ' @ ' + result.target_fps + ' fps（' + result.asset_id.slice(0, 12) + '…）';
    notify('一站式自动预处理并登记完成。');
  });
  bindForm('rawImportForm', async function (form) {
    var status = document.getElementById('rawImportStatus');
    status.textContent = '正在转换并检查 RAW，请稍候……';
    var rawWh = form.get('resolution').split('x');
    var result;
    try {
      result = await api('/api/video/raw-imports', {path: form.get('path'), operator: form.get('operator'),
        width: Number(rawWh[0]), height: Number(rawWh[1]),
        pixel_format: form.get('pixel_format'), fps: form.get('fps')});
    } catch (error) { status.textContent = 'RAW 请求失败：' + error.message; throw error; }
    if (result.status !== 'REGISTERED') {
      status.textContent = 'RAW 转换或登记失败：' + result.error + '；可能的输出路径：' + result.output_path;
      return;
    }
    await refreshAssets(result.asset_id);
    status.replaceChildren(document.createTextNode('资源已登记；未复制标注。'));
    var link = document.createElement('a');
    link.href = '/api/video/raw-imports/' + encodeURIComponent(result.conversion_id);
    link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 查看 RAW 来源记录'; status.appendChild(link);
    notify('RAW 离线导入并登记完成。');
  });
  bindForm('elementaryImportForm', async function (form) {
    var status = document.getElementById('elementaryImportStatus');
    status.textContent = '正在转换并检查裸码流，请稍候……';
    var result;
    try {
      result = await api('/api/video/elementary-imports', {path: form.get('path'), operator: form.get('operator'),
        codec: form.get('codec'), fps: form.get('fps')});
    } catch (error) { status.textContent = '码流导入请求失败：' + error.message; throw error; }
    if (result.status !== 'REGISTERED') {
      status.textContent = '码流转换或登记失败：' + result.error + '；可能的输出路径：' + result.output_path;
      return;
    }
    await refreshAssets(result.asset_id);
    status.replaceChildren(document.createTextNode('资源已登记；时间按声明帧率生成，未复制标注。'));
    var link = document.createElement('a');
    link.href = '/api/video/elementary-imports/' + encodeURIComponent(result.conversion_id);
    link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 查看码流来源记录'; status.appendChild(link);
    notify('裸码流离线导入并登记完成。');
  });
  async function refreshPathHistory() {
    if (!select.value) { throw new Error('请先选择已登记资源'); }
    var history = await api('/api/video/assets/' + encodeURIComponent(select.value) + '/path-history');
    list('pathHistory', history.map(function (entry) {
      return entry.created_at + ' · ' + entry.operator + ' · ' + entry.old_path + ' → ' + entry.new_path;
    }));
  }
  bindForm('relinkForm', async function (form) {
    if (!select.value) { throw new Error('请先选择已登记资源'); }
    var selected = select.value;
    notify('正在核对新文件哈希，请稍候……');
    await api('/api/video/assets/' + encodeURIComponent(selected) + '/relink',
      {path: form.get('path'), operator: form.get('operator')});
    await refreshAssets(selected);
    await refreshPathHistory();
    notify('资源路径已修复，原标注和策略保持不变。');
  });
  bindForm('normalizeForm', async function (form) {
    var current = requireAsset(), status = document.getElementById('normalizeStatus');
    status.textContent = '正在离线转换并检查视频，请稍候……';
    var normWh = form.get('resolution').split('x');
    var result;
    try {
      result = await api('/api/video/assets/' + encodeURIComponent(current.sha256) + '/normalize',
        {operator: form.get('operator'), fps: form.get('fps').trim(),
          width: Number(normWh[0]), height: Number(normWh[1])});
    } catch (error) { status.textContent = '转换请求失败：' + error.message; throw error; }
    if (result.status !== 'REGISTERED') {
      status.textContent = '转换或登记失败：' + result.error + '；输出路径：' + result.output_path;
      return;
    }
    await refreshAssets(result.asset_id);
    status.replaceChildren(document.createTextNode('已登记新资源；标注未复制。'));
    var link = document.createElement('a');
    link.href = '/api/video/normalizations/' + encodeURIComponent(result.conversion_id);
    link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 查看来源记录'; status.appendChild(link);
    notify('离线转换并登记完成。');
  });
  document.getElementById('showPathHistory').addEventListener('click', function () {
    refreshPathHistory().catch(function (error) { notify(error.message); });
  });
  bindForm('uploadForm', async function (form) {
    var file = form.get('video');
    if (!file || !file.size || file.size > 512 * 1024 * 1024) { throw new Error('请选择不超过 512 MiB 的非空视频'); }
    notify('正在上传并检查视频，请稍候……');
    var response = await fetch('/api/video/uploads?operator=' + encodeURIComponent(form.get('operator')), {
      method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file
    });
    var result = await response.json();
    if (!response.ok) { throw new Error(result.error || '视频上传失败'); }
    await refreshAssets(result.asset_id);
    notify('视频上传并登记完成。');
  });
  bindForm('annotationForm', async function (form) {
    var index = Number(frameInput.value);
    showFrame();
    var details = {};
    [['target', 'target_id'], ['category', 'category'], ['event', 'event'],
      ['coordinate_system', 'coordinate_system'], ['attitude', 'attitude'], ['notes', 'notes']].forEach(function (entry) {
      if (form.get(entry[0]).trim()) { details[entry[1]] = form.get(entry[0]).trim(); }
    });
    var box = ['box_x', 'box_y', 'box_width', 'box_height'].map(function (key) { return form.get(key); });
    if (box.some(function (value) { return value !== ''; })) {
      if (box.some(function (value) { return value === ''; })) { throw new Error('目标框须填写完整'); }
      var numbers = box.map(Number);
      if (!numbers.every(Number.isInteger) || numbers[0] < 0 || numbers[1] < 0 || numbers[2] <= 0 || numbers[3] <= 0 ||
          numbers[0] + numbers[2] > asset.width || numbers[1] + numbers[3] > asset.height) {
        throw new Error('目标框必须位于原视频画面内');
      }
      details.bounding_box = { x: numbers[0], y: numbers[1], width: numbers[2], height: numbers[3] };
    }
    var longitude = form.get('longitude'), latitude = form.get('latitude');
    if (longitude !== '' || latitude !== '') {
      if (longitude === '' || latitude === '') { throw new Error('经度和纬度须同时填写'); }
      details.longitude = Number(longitude); details.latitude = Number(latitude);
    }
    await api('/api/video/assets/' + encodeURIComponent(requireAsset().sha256) + '/annotations', {
      frame_index: index, label: form.get('label'), phase: form.get('phase'),
      details: details, operator: form.get('operator')
    });
    await refreshAnnotations(); notify('标注已保存。');
  });
  bindForm('policyForm', async function (form) {
    if (policySaving) { return; }
    var status = document.getElementById('policyStatus');
    var button = document.querySelector('#policyForm button[type="submit"]');
    policySaving = true; button.disabled = true;
    status.hidden = false; status.textContent = '正在保存策略，请稍候……';
    try {
    var kind = form.get('trigger_kind');
    var value = kind === 'MANUAL' ? null : form.get('trigger_value');
    if (kind === 'MODEL_STEP') {
      if (!/^\d+$/.test(value)) { throw new Error('模型步号必须为非负整数'); }
      value = Number(value);
      if (!Number.isSafeInteger(value)) { throw new Error('模型步号超出范围'); }
    }
    var result = await api('/api/video/policies', { asset_id: requireAsset().sha256, run_id: form.get('run_id'),
      model_version: form.get('model_version'), scene_version: form.get('scene_version'), trigger_kind: kind,
      trigger_value: value, loop: form.has('loop'), operator: form.get('operator') });
    ['singleFrameForm', 'softwareRunForm', 'algorithmRunForm', 'fieldRunForm'].forEach(function (id) {
      document.querySelector('#' + id + ' [name="policy_id"]').value = result.policy_id;
    });
    document.querySelector('#queryForm [name="run_id"]').value = form.get('run_id');
    document.querySelector('#reportsForm [name="run_id"]').value = form.get('run_id');
    status.replaceChildren(document.createTextNode('保存成功！策略 ID：' + result.policy_id + '。已自动填入联调表单。 '));
    var next = document.createElement('button');
    next.type = 'button'; next.className = 'secondary'; next.textContent = '前往本机自检';
    next.addEventListener('click', function () { window.location.hash = 'simulation'; });
    status.appendChild(next);
    notify('策略已保存，ID：' + result.policy_id + '。尚未执行注入。');
    } catch (error) {
      status.textContent = '保存失败：' + error.message;
      throw error;
    } finally { policySaving = false; button.disabled = false; }
  });
  bindForm('queryForm', async function (form) {
    var policies = await api('/api/video/policies?run_id=' + encodeURIComponent(form.get('run_id')));
    list('policies', policies.map(function (p) { return '策略 ID：' + p.policy_id + ' · ' + p.trigger_kind + (p.trigger_value === null ? '' : ' · ' + p.trigger_value) + ' · 模型 ' + p.model_version + ' · 场景 ' + p.scene_version; }));
    notify('查询到 ' + policies.length + ' 条策略。');
  });
  bindForm('reportsForm', async function (form) {
    var query = '?run_id=' + encodeURIComponent(form.get('run_id'));
    var results = await Promise.all([api('/api/video/software-reports' + query), api('/api/video/single-frames' + query),
      api('/api/video/field-reports' + query), api('/api/video/algorithm-reports' + query),
      api('/api/video/loopback-checks' + query), api('/api/video/gazebo-reports' + query), api('/api/video/live-comparisons' + query),
      api('/api/video/target-reports' + query), api('/api/video/ssh-file-reports' + query)]);
    var reports = results[0], singles = results[1], fields = results[2], algorithms = results[3], checks = results[4], gazebo = results[5], comparisons = results[6], targets = results[7], sshFiles = results[8];
    var target = document.getElementById('reports');
    target.replaceChildren();
    reports.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/software-reports/' + encodeURIComponent(report.report_id);
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = '连续模拟 · ' + report.created_utc + ' · ' + report.state + ' · ' + (report.summary ? report.summary.outcome : '旧格式');
      item.appendChild(link); target.appendChild(item);
    });
    singles.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/single-frames/' + encodeURIComponent(report.report_id);
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = '单帧联调 · ' + report.created_utc + ' · 第 ' + report.frame_index + ' 帧 · ' + report.status;
      item.appendChild(link); target.appendChild(item);
    });
    fields.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/field-reports/' + encodeURIComponent(report.report_id);
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = 'RS422 草案联调 · ' + report.created_utc + ' · ' + report.state + ' · ' + report.transmission_scope;
      item.appendChild(link); target.appendChild(item);
    });
    algorithms.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/algorithm-reports/' + encodeURIComponent(report.report_id) + '/summary';
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = '模型算法联调 · ' + (report.created_utc || '时间未记录') + ' · ' + report.status +
        ' · 处理 ' + report.frames_processed + '/' + report.frames_sent + ' 帧';
      item.appendChild(link);
      ['sender', 'receiver', 'algorithm'].forEach(function (name) {
        var detail = document.createElement('a');
        detail.href = '/api/video/algorithm-reports/' + encodeURIComponent(report.report_id) + '/' + name;
        detail.target = '_blank'; detail.rel = 'noopener'; detail.textContent = ' ' + name;
        item.appendChild(detail);
      });
      target.appendChild(item);
    });
    gazebo.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/gazebo-reports/' + encodeURIComponent(report.report_id) + '/summary';
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = 'Gazebo 跨机联调 · ' + report.report_id + ' · ' + report.state + ' · 注入机报告 ' + report.sender_report;
      item.appendChild(link);
      if (report.sender_report === 'SAVED') {
        var detail = document.createElement('a');
        detail.href = '/api/video/gazebo-reports/' + encodeURIComponent(report.report_id) + '/sender';
        detail.target = '_blank'; detail.rel = 'noopener'; detail.textContent = ' 注入机发送报告';
        item.appendChild(detail);
      }
      target.appendChild(item);
    });
    sshFiles.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/ssh-file-reports/' + encodeURIComponent(report.report_id) + '/summary';
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = '文件跨机模型观察 · 进程 ' + report.state + (report.sender_summary ? ' · 回放 ' + report.sender_summary.outcome : '') + ' · ' + report.report_id;
      item.appendChild(link);
      if (report.sender_report === 'SAVED') {
        var detail = document.createElement('a');
        detail.href = '/api/video/ssh-file-reports/' + encodeURIComponent(report.report_id) + '/sender';
        detail.target = '_blank'; detail.rel = 'noopener'; detail.textContent = ' 发送报告'; item.appendChild(detail);
      }
      target.appendChild(item);
    });
    targets.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/target-reports/' + encodeURIComponent(report.target_report_id) + '/' + (report.mode === 'algorithm' ? 'summary' : 'receiver');
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = '模型端接收 · ' + report.target_report_id + ' · ' + report.mode + ' · ' + report.status;
      item.appendChild(link); target.appendChild(item);
    });
    comparisons.forEach(function (report) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/live-comparisons/' + encodeURIComponent(report.comparison_id);
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = (report.source_kind === 'SSH_FILE' ? '文件跨机对照' : '实时源对照') + ' · ' + report.status + ' · 发送 ' + report.sent + ' 帧，' +
        (report.comparison_mode === 'DELIVERY' ? '接收确认 ' + report.receiver_acknowledged : '算法处理 ' + report.processed) + ' 帧';
      item.appendChild(link); target.appendChild(item);
    });
    checks.forEach(function (check) {
      var item = document.createElement('li'), link = document.createElement('a');
      link.href = '/api/video/loopback-checks/' + encodeURIComponent(check.check_id) + '/result';
      link.target = '_blank'; link.rel = 'noopener';
      link.textContent = '本机收发自检 · ' + (check.created_utc || '时间未记录') + ' · ' + check.status +
        ' · 匹配 ' + check.frames_matched + '/' + check.frames_sent + ' 帧';
      item.appendChild(link);
      ['sender', 'receiver', 'comparison'].forEach(function (name) {
        var detail = document.createElement('a');
        detail.href = '/api/video/loopback-checks/' + encodeURIComponent(check.check_id) + '/' + name;
        detail.target = '_blank'; detail.rel = 'noopener'; detail.textContent = ' ' + name;
        item.appendChild(detail);
      });
      target.appendChild(item);
    });
    notify('查询到 ' + reports.length + ' 份连续模拟、' + singles.length + ' 份单帧、' + fields.length +
      ' 份串口草案、' + algorithms.length + ' 份模型算法、' + checks.length + ' 份收发自检、' + gazebo.length + ' 份 Gazebo 发送、' + sshFiles.length + ' 份文件跨机观察、' + targets.length + ' 份目标接收和 ' + comparisons.length + ' 份实时源对照。');
  });
  bindForm('liveCompareForm', async function (form) {
    var payload = {target_report_id: form.get('target_report_id').trim(), comparison_mode: form.get('comparison_mode')};
    payload[form.get('source_kind') === 'SSH_FILE' ? 'ssh_file_report_id' : 'gazebo_report_id'] = form.get('gazebo_report_id').trim();
    var result = await api('/api/video/live-comparisons', payload);
    var status = document.getElementById('liveCompareStatus');
    var playback = {RECORDED_COMPLETE: '按发送记录完整', RECORDED_INCOMPLETE: '按发送记录不完整', NOT_VERIFIED: '未验证'};
    var accounting = result.live_frame_accounting;
    status.replaceChildren(document.createTextNode('对照结果：' + result.status + '；发送 ' + result.sent + ' 帧，' +
      (payload.comparison_mode === 'DELIVERY' ? '接收端确认 ' + result.receiver_acknowledged + ' 帧；不证明模型或算法使用。' :
        '算法处理 ' + result.processed + ' 帧。') + (result.ssh_state_observations_checked !== null && result.ssh_state_observations_checked !== undefined ?
        ' 模型观察对照 ' + result.ssh_state_observations_checked + ' 帧，不匹配 ' + result.ssh_state_observation_unmatched + ' 帧；未认证同步。' : '') + (accounting ? ' 已发送过时隙的选帧跳过 ' +
      (accounting.selection_drop_reasons.SLOT_ALREADY_SENT || 0) + ' 帧，记录到的目标时隙跳过 ' +
      (accounting.recorded_skipped_target_slots === null ? '未知' : accounting.recorded_skipped_target_slots) +
      ' 次，接收端丢弃 ' + result.receiver_dropped_frames + ' 帧；' : '') + ' 源播放完整性：' +
      (playback[result.source_playback_completeness] || '未验证') + '；不认证报告来源。'));
    var link = document.createElement('a');
    link.href = '/api/video/live-comparisons/' + encodeURIComponent(result.comparison_id);
    link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 查看对照报告'; status.appendChild(link);
  });
  bindForm('fieldRunForm', async function (form) {
    if (activeFieldRun) { throw new Error('请先等待当前现场联调结束'); }
    function optional(key) { return form.get(key).trim() || null; }
    var backupPort = optional('backup_port');
    var result = await api('/api/video/field-runs', {
      policy_id: form.get('policy_id').trim(), primary: form.get('primary').trim(), secondary: form.get('secondary').trim(),
      baud: Number(form.get('baud')), sync_format: form.get('sync_format'), max_late_steps: Number(form.get('max_late_steps')),
      timeout_ms: Number(form.get('timeout_ms')), initial_timeout_ms: Number(form.get('initial_timeout_ms')),
      seconds: Number(form.get('seconds')), port: Number(form.get('port')), network_destination: optional('network_destination'),
      network_source: optional('network_source'), output_interface: optional('output_interface'),
      backup_destination: optional('backup_destination'), backup_port: backupPort === null ? null : Number(backupPort),
      backup_source: optional('backup_source'), backup_interface: optional('backup_interface'),
      manual: form.has('manual'), event: optional('event'), operator: form.get('operator').trim(),
      acknowledge: form.has('acknowledge')
    });
    activeFieldRun = result.field_run_id;
    var status = document.getElementById('fieldRunStatus');
    document.getElementById('stopFieldRun').disabled = false;
    status.textContent = '已提交，正在准备；硬件同步未验证。ID：' + activeFieldRun;
    async function update() {
      try {
        var state = await api('/api/video/field-runs/' + encodeURIComponent(result.field_run_id));
        if (['PREPARING', 'WAITING_DRAFT_SYNC', 'STOPPING'].includes(state.state)) {
          status.textContent = '现场联调：' + state.state + '（等待或处理草案同步）；硬件同步未验证。';
          setTimeout(update, 500); return;
        }
        activeFieldRun = null;
        document.getElementById('stopFieldRun').disabled = true;
        status.replaceChildren(document.createTextNode(state.state === 'FAILED' ? '联调失败：' + state.error :
          '进程结束：' + state.run_state + '；硬件同步和目标消费未验证。'));
        if (state.report_path) {
          var link = document.createElement('a');
          link.href = '/api/video/field-reports/' + encodeURIComponent(result.field_run_id);
          link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 查看现场联调报告'; status.appendChild(link);
        }
      } catch (error) { status.textContent = '状态查询失败：' + error.message; }
    }
    setTimeout(update, 500);
  });
  document.getElementById('stopFieldRun').addEventListener('click', async function () {
    try {
      await api('/api/video/field-runs/' + encodeURIComponent(activeFieldRun) + '/stop', {});
      this.disabled = true;
      document.getElementById('fieldRunStatus').textContent = '停止请求已提交，正在关闭串口并保存报告。';
    } catch (error) { notify(error.message); }
  });
  bindForm('singleFrameForm', async function (form) {
    var current = requireAsset(), status = document.getElementById('singleFrameStatus');
    var frame = Number(frameInput.value), step = Number(form.get('model_step')), port = Number(form.get('port'));
    if (!Number.isSafeInteger(frame) || frame < 0 || frame >= current.frames.length ||
        !Number.isSafeInteger(step) || step < 0 || !Number.isInteger(port) || port < 1 || port > 65535) {
      throw new Error('单帧参数无效');
    }
    status.textContent = '正在准备并发送本机单帧……';
    var result;
    try {
      result = await api('/api/video/single-frames', {asset_id: current.sha256, policy_id: form.get('policy_id'),
        frame: frame, model_step: step, port: port});
    } catch (error) { status.textContent = '单帧请求失败：' + error.message; throw error; }
    status.replaceChildren(document.createTextNode(result.status === 'LOCAL_UDP_SENT' ? '本机发送完成；不代表目标端消费。' : '单帧失败：' + result.error));
    if (result.report_id) {
      var link = document.createElement('a');
      link.href = '/api/video/single-frames/' + encodeURIComponent(result.report_id);
      link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 查看报告'; status.appendChild(link);
    }
  });
  bindForm('sshFileRunForm', async function (form) {
    if (activeSshFileRun) { throw new Error('请先停止当前文件跨机联调'); }
    var status = document.getElementById('sshFileRunStatus'), payload = {};
    ['ssh_target', 'control_socket', 'remote_dir', 'remote_python', 'remote_db', 'remote_report_dir', 'policy',
      'source', 'destination', 'interface', 'trigger'].forEach(function (key) { payload[key] = form.get(key).trim(); });
    ['port', 'model_port', 'seconds', 'poll_ms', 'max_late_steps'].forEach(function (key) { payload[key] = Number(form.get(key)); });
    payload.event = payload.trigger === 'EVENT' ? form.get('event').trim() : null;
    payload.clock_only = form.has('clock_only');
    payload.include_model_observation = form.has('include_model_observation');
    payload.model_contract = form.get('model_contract').trim() || null;
    payload.require_contract_digest = form.has('require_contract_digest');
    if (form.has('external_enable')) { payload.external = {
      bind: form.get('external_bind').trim(), port: Number(form.get('external_port')),
      key_path: form.get('external_key_path').trim(), client_id: form.get('external_client_id').trim(),
      transport: form.get('external_transport'), acknowledge: form.has('external_acknowledge')
    }; }
    payload.acknowledge = form.has('acknowledge');
    var started = await api('/api/video/ssh-file-runs', payload);
    activeSshFileRun = started.ssh_file_run_id;
    document.getElementById('stopSshFileRun').disabled = false;
    async function update() {
      try {
        var result = await api('/api/video/ssh-file-runs/' + encodeURIComponent(started.ssh_file_run_id));
        document.getElementById('triggerSshFileRun').disabled = !(result.state === 'RUNNING' && result.trigger_listener);
        status.textContent = '运行 ID：' + started.ssh_file_run_id + '\n进程状态：' + result.state + '\n时钟查询：' +
          (result.clock_only ? '候选轻量时钟' : '完整状态') + '\n注入机报告：' + result.remote_report +
          (result.trigger_listener ? '\n注入机触发监听：' + result.trigger_listener.transport.toUpperCase() + ' ' + result.trigger_listener.address[0] + ':' + result.trigger_listener.address[1] : '') +
          (result.output ? '\n' + result.output : '');
        if (result.state === 'COLLECTING') { document.getElementById('stopSshFileRun').disabled = true; }
        if (result.state === 'RUNNING' || result.state === 'STOPPING' || result.state === 'COLLECTING') { setTimeout(update, 500); return; }
        activeSshFileRun = null;
        document.getElementById('triggerSshFileRun').disabled = true;
        document.getElementById('stopSshFileRun').disabled = true;
        if (result.sender_summary) {
          status.appendChild(document.createTextNode('\n回放结论：' + result.sender_summary.outcome + '；发送 ' + result.sender_summary.frames_sent + ' 帧，迟到丢弃 ' +
            result.sender_summary.frames_late_dropped + ' 帧，未就绪 ' + result.sender_summary.frames_not_ready + ' 帧。'));
        }
        if (!result.local_save_error) {
          var link = document.createElement('a');
          link.href = '/api/video/ssh-file-reports/' + encodeURIComponent(started.ssh_file_run_id) + '/summary';
          link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 本机运行记录'; status.appendChild(link);
          if (result.sender_report === 'SAVED') {
            var detail = document.createElement('a');
            detail.href = '/api/video/ssh-file-reports/' + encodeURIComponent(started.ssh_file_run_id) + '/sender';
            detail.target = '_blank'; detail.rel = 'noopener'; detail.textContent = ' 注入机发送报告'; status.appendChild(detail);
          } else { status.appendChild(document.createTextNode(' 报告读取失败：' + (result.sender_report_error || '未知错误'))); }
        } else { status.appendChild(document.createTextNode(' 本机记录保存失败：' + result.local_save_error)); }
      } catch (error) { status.textContent = '状态查询失败：' + error.message; }
    }
    status.textContent = '正在启动文件跨机联调：' + activeSshFileRun;
    setTimeout(update, 500);
  });
  document.getElementById('stopSshFileRun').addEventListener('click', async function () {
    if (!activeSshFileRun) { return; }
    try { await api('/api/video/ssh-file-runs/' + encodeURIComponent(activeSshFileRun) + '/stop', {}); }
    catch (error) { document.getElementById('sshFileRunStatus').textContent = error.message; }
  });
  document.getElementById('triggerSshFileRun').addEventListener('click', async function () {
    if (!activeSshFileRun) { return; }
    var status = document.getElementById('sshFileControlStatus');
    this.disabled = true;
    try {
      var response = await api('/api/video/ssh-file-runs/' + encodeURIComponent(activeSshFileRun) + '/trigger', {});
      status.textContent = '未认证响应：' + JSON.stringify(response.response_unverified) + '；实际效果请查看运行报告。';
    } catch (error) { status.textContent = error.message + '；请检查运行状态和报告，不要盲目重试。'; }
  });
  document.getElementById('applyModelBinding').addEventListener('click', async function () {
    var status = document.getElementById('modelBindingStatus');
    var file = document.getElementById('modelBindingFile').files[0];
    if (!file) { status.textContent = '请先选择模型接入配置 JSON。'; return; }
    this.disabled = true;
    try {
      var binding = await api('/api/video/model-binding-check', JSON.parse(await file.text()));
      var pose = document.getElementById('gazeboPoseForm');
      var video = document.getElementById('gazeboRunForm');
      var sshFile = document.getElementById('sshFileRunForm');
      pose.elements.model_port.value = binding.model_port;
      pose.elements.contract.value = binding.contract;
      pose.elements.entity.value = binding.entity;
      ['origin_x', 'origin_y', 'origin_z'].forEach(function (key, i) { pose.elements[key].value = binding.origin_enu_m[i]; });
      video.elements.model_port.value = binding.model_port;
      video.elements.model_contract.value = binding.contract;
      video.elements.topic.value = binding.camera_topic;
      video.elements.sampled_state_entity.value = binding.entity;
      sshFile.elements.model_port.value = binding.model_port;
      sshFile.elements.model_contract.value = binding.contract;
      status.textContent = '已填入 ' + binding.model_name + '（' + (binding.vehicle_kind || '未声明类型') + '），契约 SHA-256：' + binding.contract_sha256 + '。运行模型、相机、同步均未验证；请检查场景原点和载体后再启动。';
    } catch (error) { status.textContent = '配置检查失败：' + error.message; }
    finally { this.disabled = false; }
  });
  document.getElementById('checkPoseModel').addEventListener('click', async function () {
    var form = new FormData(document.getElementById('gazeboPoseForm'));
    var status = document.getElementById('poseModelCheckStatus');
    this.disabled = true;
    status.textContent = '正在只读检查模型与契约……';
    try {
      var result = await api('/api/video/model-contract-check', {
        model_port: Number(form.get('model_port')), contract: form.get('contract').trim(),
        require_contract_digest: form.has('require_contract_digest')
      });
      status.textContent = '模型：' + result.model_name + '；类型：' + (result.vehicle_kind || '未声明') +
        '；配置版本：' + result.model_revision + '\n模型状态：' + result.lifecycle + '；步号：' + result.model_step +
        '；仿真秒：' + result.model_sim_time_s + '\n契约 SHA-256：' + result.contract_sha256 +
        '\n摘要核验：' + (result.contract_binding === 'MATCHES_REPORTED_DIGEST' ? '与模型自报值匹配' : '模型未报告摘要，未验证') +
        '。该检查不启动载体，不认证状态来源或时间同步。';
    } catch (error) { status.textContent = '模型契约检查失败：' + error.message; }
    finally { this.disabled = false; }
  });
  bindForm('gazeboPoseForm', async function (form) {
    if (activeGazeboPose) { throw new Error('请先停止当前位姿桥'); }
    var status = document.getElementById('gazeboPoseStatus');
    var run = await api('/api/video/gazebo-pose-runs', {
      model_port: Number(form.get('model_port')), contract: form.get('contract').trim(), entity: form.get('entity').trim(),
      origin: ['origin_x', 'origin_y', 'origin_z'].map(function (key) { return Number(form.get(key)); }),
      interval: Number(form.get('interval')), seconds: Number(form.get('seconds')), acknowledge: form.has('acknowledge'),
      require_contract_digest: form.has('require_contract_digest')
    });
    activeGazeboPose = run.pose_run_id;
    document.getElementById('stopGazeboPose').disabled = false;
    async function update() {
      try {
        var result = await api('/api/video/gazebo-pose-runs/' + encodeURIComponent(run.pose_run_id));
        status.textContent = '运行 ID：' + run.pose_run_id + '\n状态：' + result.state + (result.state === 'RUNNING' ? '（启动中或运行中）' : '') + (result.output ? '\n' + result.output : '');
        if (result.state === 'RUNNING' || result.state === 'STOPPING') { setTimeout(update, 500); return; }
        activeGazeboPose = null;
        document.getElementById('stopGazeboPose').disabled = true;
        if (result.report_available) {
          var report = document.createElement('a');
          report.href = '/api/video/gazebo-pose-runs/' + encodeURIComponent(run.pose_run_id) + '/report';
          report.target = '_blank'; report.rel = 'noopener'; report.textContent = ' 位姿桥观察报告（JSONL）';
          status.appendChild(report);
        }
      } catch (error) { status.textContent = '位姿桥状态查询失败：' + error.message; }
    }
    status.textContent = '位姿桥启动中：' + activeGazeboPose;
    setTimeout(update, 500);
  });
  document.getElementById('stopGazeboPose').addEventListener('click', async function () {
    if (!activeGazeboPose) { return; }
    try { await api('/api/video/gazebo-pose-runs/' + encodeURIComponent(activeGazeboPose) + '/stop', {}); }
    catch (error) { document.getElementById('gazeboPoseStatus').textContent = error.message; }
  });
  document.getElementById('useTargetForGazebo').addEventListener('click', function () {
    if (!currentTarget) { return; }
    if (currentTarget.bind[0].startsWith('127.')) {
      notify('当前接收地址是本机回环地址，注入机无法跨机发送；请改用模型机的网络地址重新监听。');
      return;
    }
    var form = document.getElementById('gazeboRunForm');
    form.elements.destination.value = currentTarget.bind[0];
    form.elements.port.value = currentTarget.bind[1];
    form.elements.run_id.value = currentTarget.runId;
    notify('已复制当前监听地址、端口和试验 ID；请核对其余发送参数。');
  });
  bindForm('gazeboRunForm', async function (form) {
    if (activeGazeboRun) { throw new Error('请先停止当前视频联调'); }
    var status = document.getElementById('gazeboRunStatus');
    var payload = {};
    ['ssh_target', 'control_socket', 'remote_dir', 'remote_python', 'destination', 'source', 'interface', 'run_id', 'topic'].forEach(function (key) { payload[key] = form.get(key).trim(); });
    ['port', 'seconds', 'fps'].forEach(function (key) { payload[key] = Number(form.get(key)); });
    payload.model_port = form.get('model_port') ? Number(form.get('model_port')) : null;
    payload.model_contract = form.get('model_contract').trim() || null;
    payload.require_model_contract_digest = form.has('require_model_contract_digest');
    if (form.has('bind_active_pose')) {
      if (!activeGazeboPose) { throw new Error('请先启动位姿桥并等待其发布位姿'); }
      payload.pose_run_id = activeGazeboPose;
      payload.model_port = null;
      payload.model_contract = null;
      payload.require_model_contract_digest = false;
    }
    payload.camera_geometry = form.has('camera_geometry');
    if (form.has('sampled_state_enable')) { payload.sampled_state = {
      topic: form.get('sampled_state_topic').trim(), entity: form.get('sampled_state_entity').trim()
    }; }
    if (payload.sampled_state && form.has('sampled_state_model')) { payload.sampled_state.include_model = true; }
    payload.selection_policy = form.get('selection_policy');
    if (form.get('resolution')) {
      var wh = form.get('resolution').split('x');
      payload.width = Number(wh[0]);
      payload.height = Number(wh[1]);
    }
    payload.direct_tcp = form.has('direct_tcp');
    if (payload.sampled_state && form.has('sampled_paired_enable')) { payload.sampled_state.paired_topic = form.get('sampled_paired_topic').trim(); }
    if (form.has('trigger_enable')) { payload.external = {
      bind: form.get('trigger_bind').trim(), port: Number(form.get('trigger_port')),
      key_path: form.get('trigger_key_path').trim(), client_id: form.get('trigger_client_id').trim(),
      kind: form.get('trigger_kind'), value: form.get('trigger_kind') === 'EVENT' ? form.get('trigger_value').trim() : null,
      transport: form.get('trigger_transport'), acknowledge: form.has('trigger_acknowledge')
    }; }
    if (payload.external && form.has('trigger_control')) { payload.external.enable_control = true; }
    if (payload.external && form.has('trigger_single_frame')) { payload.external.single_frame_per_trigger = true; }
    payload.acknowledge = form.has('acknowledge');
    var run = await api('/api/video/gazebo-runs', payload);
    activeGazeboRun = run.gazebo_run_id;
    document.getElementById('stopGazeboRun').disabled = false;
    status.textContent = '联调启动中：' + activeGazeboRun;
    async function update() {
      try {
        var result = await api('/api/video/gazebo-runs/' + encodeURIComponent(run.gazebo_run_id));
        var listener = result.trigger_listener;
        var ready = result.state === 'RUNNING' && !!listener;
        document.getElementById('triggerGazeboRun').disabled = !ready;
        document.getElementById('pauseGazeboRun').disabled = !ready || !result.trigger_control_enabled;
        document.getElementById('resumeGazeboRun').disabled = !ready || !result.trigger_control_enabled;
        document.getElementById('externalStopGazeboRun').disabled = !ready || !result.trigger_control_enabled;
        var stopReasons = {POSE_BRIDGE_STOP_REQUESTED: '位姿桥被手动停止',
          POSE_BRIDGE_COMPLETED: '位姿桥运行到时结束', POSE_BRIDGE_FAILED: '位姿桥异常退出'};
        status.textContent = '运行 ID：' + run.gazebo_run_id + '\n状态：' + result.state + '\n注入机报告：' + result.remote_report +
          (result.stop_reason ? '\n停止原因：' + (stopReasons[result.stop_reason] || result.stop_reason) : '') +
          (listener ? '\n注入机触发监听：' + listener.transport.toUpperCase() + ' ' + listener.address[0] + ':' + listener.address[1] + '（仅表示监听已启动，视频源未就绪时触发可能被拒绝）' : '') +
          (result.output ? '\n' + result.output : '');
        if (result.state === 'COLLECTING') { document.getElementById('stopGazeboRun').disabled = true; }
        if (result.state === 'RUNNING' || result.state === 'STOPPING' || result.state === 'COLLECTING') { setTimeout(update, 500); return; }
        activeGazeboRun = null;
        document.getElementById('stopGazeboRun').disabled = true;
        if (!result.local_save_error) {
          var link = document.createElement('a');
          link.href = '/api/video/gazebo-reports/' + encodeURIComponent(run.gazebo_run_id) + '/summary';
          link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' 本机运行记录'; status.appendChild(link);
          if (result.sender_report === 'SAVED') {
            var detail = document.createElement('a');
            detail.href = '/api/video/gazebo-reports/' + encodeURIComponent(run.gazebo_run_id) + '/sender';
            detail.target = '_blank'; detail.rel = 'noopener'; detail.textContent = ' 注入机发送报告'; status.appendChild(detail);
          } else { status.appendChild(document.createTextNode(' 注入机报告：' + result.sender_report + ' ' + (result.sender_report_error || ''))); }
        } else { status.appendChild(document.createTextNode(' 本机记录保存失败：' + result.local_save_error)); }
      } catch (error) { status.textContent = '状态查询失败：' + error.message; }
    }
    setTimeout(update, 500);
  });
  document.getElementById('stopGazeboRun').addEventListener('click', async function () {
    if (!activeGazeboRun) { return; }
    try { await api('/api/video/gazebo-runs/' + encodeURIComponent(activeGazeboRun) + '/stop', {}); }
    catch (error) { document.getElementById('gazeboRunStatus').textContent = error.message; }
  });
  [['triggerGazeboRun', 'trigger'], ['pauseGazeboRun', 'pause'], ['resumeGazeboRun', 'resume'], ['externalStopGazeboRun', 'external-stop']].forEach(function (entry) {
    document.getElementById(entry[0]).addEventListener('click', async function () {
      if (!activeGazeboRun) { return; }
      var status = document.getElementById('gazeboControlStatus');
      this.disabled = true;
      try {
        var response = await api('/api/video/gazebo-runs/' + encodeURIComponent(activeGazeboRun) + '/' + entry[1], {});
        status.textContent = '未认证响应：' + JSON.stringify(response.response_unverified) + '；实际效果请查看运行报告。';
      } catch (error) { status.textContent = error.message + '；请检查运行状态和报告，不要盲目重试。'; }
    });
  });
  bindForm('targetRunForm', async function (form) {
    if (activeTargetRun) { throw new Error('请先等待当前接收运行结束'); }
    var status = document.getElementById('targetRunStatus');
    var requestedRunId = form.get('run_id').trim();
    var run = await api('/api/video/target-runs', {bind: form.get('bind').trim(), port: Number(form.get('port')),
      run_id: form.get('run_id').trim(), seconds: Number(form.get('seconds')), decoder: form.get('decoder'),
      mode: form.get('mode'), sink_port: form.get('mode') === 'simulink' ? Number(form.get('sink_port')) : null,
      warmup: form.has('warmup'), queue_frames: Number(form.get('queue_frames')),
      backup_source: form.get('backup_source').trim() || null, acknowledge: form.has('acknowledge')});
    activeTargetRun = run.target_run_id;
    document.getElementById('stopTargetRun').disabled = false;
    status.textContent = '正在准备接收，ID：' + activeTargetRun;
    async function update() {
      try {
        var result = await api('/api/video/target-runs/' + encodeURIComponent(run.target_run_id));
        if (result.state === 'PREPARING' || result.state === 'LISTENING' || result.state === 'STOPPING') {
          currentTarget = result.state === 'LISTENING' ? {bind: result.bind, runId: requestedRunId} : null;
          document.getElementById('useTargetForGazebo').disabled = !currentTarget;
          status.textContent = result.state === 'LISTENING' ? '已监听 ' + result.bind[0] + ':' + result.bind[1] + '；可以启动发送。' +
            (result.progress ? ' 已确认 ' + result.progress.acknowledged + ' 帧，接收丢弃 ' + result.progress.dropped_frames + ' 帧；仅为运行中统计。' : '') :
            result.state === 'STOPPING' ? '正在停止并保存报告……' : '正在准备接收……';
          setTimeout(update, 500); return;
        }
        activeTargetRun = null;
        currentTarget = null;
        document.getElementById('useTargetForGazebo').disabled = true;
        document.getElementById('stopTargetRun').disabled = true;
        if (result.mode === 'simulink' && result.receiver) {
          var delivered = result.receiver.frames.filter(function (frame) { return frame.status === 'PEER_BYTES_ACKNOWLEDGED'; }).length;
          status.replaceChildren(document.createTextNode('接收结束：' + result.state + '；对端确认 ' + delivered +
            ' 帧，接收丢弃 ' + result.receiver.dropped_frames + ' 帧。确认读取不代表模型算法已使用。'));
          var receiverLink = document.createElement('a');
          receiverLink.href = '/api/video/target-reports/' + encodeURIComponent(run.target_run_id) + '/receiver';
          receiverLink.target = '_blank'; receiverLink.rel = 'noopener'; receiverLink.textContent = ' 接收报告'; status.appendChild(receiverLink);
          return;
        }
        if (!result.summary) { status.textContent = '接收结束，未生成完整摘要：' + (result.error || '请检查报告目录') + '；报告 ID：' + run.target_run_id; return; }
        var summary = result.summary;
        status.replaceChildren(document.createTextNode('接收运行 ID：' + run.target_run_id + '；结果：' + summary.status + '；接收确认 ' + summary.received_and_acknowledged +
          ' 帧，算法处理 ' + summary.processed + ' 帧，接收丢弃 ' + summary.receiver_dropped_frames + ' 帧。不能单独证明发送完整或模型已应用。'));
        ['summary', 'receiver', 'algorithm'].forEach(function (name) {
          var link = document.createElement('a');
          link.href = '/api/video/target-reports/' + encodeURIComponent(run.target_run_id) + '/' + name;
          link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' ' + name + ' 报告'; status.appendChild(link);
        });
      } catch (error) { currentTarget = null; document.getElementById('useTargetForGazebo').disabled = true; status.textContent = '状态查询失败：' + error.message; }
    }
    setTimeout(update, 500);
  });
  document.getElementById('stopTargetRun').addEventListener('click', async function () {
    if (!activeTargetRun) { return; }
    try {
      await api('/api/video/target-runs/' + encodeURIComponent(activeTargetRun) + '/stop', {});
      currentTarget = null;
      document.getElementById('useTargetForGazebo').disabled = true;
    }
    catch (error) { notify('停止失败：' + error.message); }
  });
  bindForm('algorithmRunForm', async function (form) {
    var status = document.getElementById('algorithmRunStatus');
    var button = document.querySelector('#algorithmRunForm button');
    button.disabled = true;
    try {
      var run = await api('/api/video/algorithm-runs', {policy_id: form.get('policy_id'),
        model_port: Number(form.get('model_port')), seconds: Number(form.get('seconds')),
        decoder: form.get('decoder'), max_late_steps: Number(form.get('max_late_steps')),
        event: form.get('event').trim() || null});
      status.textContent = '本机模型与算法联调正在运行，ID：' + run.algorithm_run_id;
      async function update() {
        try {
          var result = await api('/api/video/algorithm-runs/' + encodeURIComponent(run.algorithm_run_id));
          if (result.state === 'RUNNING') { setTimeout(update, 500); return; }
          button.disabled = false;
          if (result.summary) {
            var summary = result.summary;
            status.replaceChildren(document.createTextNode('结果：' + summary.status + '；发送 ' + summary.frames_sent +
              ' 帧，算法处理 ' + summary.frames_processed + ' 帧，SEI 匹配 ' + summary.matched_sei +
              ' 帧；发送迟到丢弃 ' + summary.sender_summary.frames_late_dropped +
              ' 帧，接收丢弃 ' + summary.receiver_dropped_frames + ' 帧。仅限本机联调。'));
            ['summary', 'sender', 'receiver', 'algorithm'].forEach(function (name) {
              var link = document.createElement('a');
              link.href = '/api/video/algorithm-reports/' + encodeURIComponent(run.algorithm_run_id) + '/' + name;
              link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' ' + name + ' 报告'; status.appendChild(link);
            });
          } else { status.textContent = '联调失败：' + result.error; }
        } catch (error) { button.disabled = false; status.textContent = '状态查询失败：' + error.message; }
      }
      setTimeout(update, 1000);
    } catch (error) { button.disabled = false; status.textContent = '启动失败：' + error.message; }
  });
  bindForm('softwareRunForm', async function (form) {
    if (activeRun) { throw new Error('请先等待当前软件联调结束'); }
    var status = document.getElementById('softwareRunStatus');
    var destination = form.get('network_destination').trim(), source = form.get('network_source').trim(),
      networkInterface = form.get('network_interface').trim();
    var network = destination || source || networkInterface || form.has('network_acknowledge') ?
      {destination: destination, source: source, interface: networkInterface,
        acknowledge: form.has('network_acknowledge')} : null;
    var external = form.has('external_enable') ?
      {bind: form.get('external_bind').trim(), port: Number(form.get('external_port')),
        key_path: form.get('external_key_path').trim(), client_id: form.get('external_client_id').trim(),
        transport: form.get('external_transport'), enable_control: form.has('external_enable_control'),
        acknowledge: form.has('external_acknowledge')} : null;
    var run = await api('/api/video/software-runs', { policy_id: form.get('policy_id'), port: Number(form.get('port')),
      seconds: Number(form.get('seconds')), start_step: Number(form.get('start_step')),
      manual: form.has('manual'), event: form.get('event').trim() || null, network: network, external: external });
    activeRun = run.software_run_id;
    document.getElementById('stopSoftwareRun').disabled = false;
    status.textContent = '软件联调已提交，正在准备或运行。ID：' + run.software_run_id;
    async function update() {
      try {
        var result = await api('/api/video/software-runs/' + encodeURIComponent(run.software_run_id));
        if (result.state === 'RUNNING' || result.state === 'STOPPING') {
          document.getElementById('pauseSoftwareRun').disabled = result.state !== 'RUNNING' || result.control_state !== 'RUNNING';
          document.getElementById('resumeSoftwareRun').disabled = result.state !== 'RUNNING' || result.control_state !== 'PAUSED';
          document.getElementById('triggerSoftwareRun').disabled = result.state !== 'RUNNING' || result.control_state !== 'ARMED' || result.trigger_kind !== 'MANUAL';
          document.getElementById('sendSoftwareEvent').disabled = result.state !== 'RUNNING' || result.control_state !== 'ARMED' || result.trigger_kind !== 'EVENT';
          var listening = result.trigger_listener;
          status.textContent = (network ? '跨机网络模拟' : '本机模拟') + '状态：' + (result.state === 'STOPPING' ? '停止中' : result.control_state) + '；ID：' + run.software_run_id +
            (listening ? '；外部监听：' + listening.transport.toUpperCase() + ' ' + listening.address[0] + ':' + listening.address[1] : external ? '；外部监听准备中' : '');
          setTimeout(update, 500); return;
        }
        activeRun = null;
        document.getElementById('stopSoftwareRun').disabled = true;
        document.getElementById('pauseSoftwareRun').disabled = true;
        document.getElementById('resumeSoftwareRun').disabled = true;
        document.getElementById('triggerSoftwareRun').disabled = true;
        document.getElementById('sendSoftwareEvent').disabled = true;
        status.textContent = result.state === 'FAILED' ? '软件联调失败：' + result.error + (result.report_path ? '；报告：' + result.report_path : '') :
          '进程已结束；软件运行状态：' + result.run_state + '；结果：' + result.summary.outcome +
          '；本机发送 ' + result.summary.frames_sent + ' 帧，迟到丢弃 ' + result.summary.frames_late_dropped +
          ' 帧，未就绪 ' + result.summary.frames_not_ready + ' 帧；报告：' + result.report_path;
      } catch (error) { status.textContent = '状态查询失败：' + error.message; }
    }
    setTimeout(update, 1000);
  });
  document.getElementById('loopbackCheck').addEventListener('click', async function () {
    var button = this, status = document.getElementById('loopbackStatus');
    var policy = document.querySelector('#softwareRunForm [name="policy_id"]').value.trim();
    var seconds = Number(document.getElementById('loopbackSeconds').value);
    if (activeRun) { notify('请先等待当前模拟联调结束'); return; }
    if (!policy || !Number.isFinite(seconds) || seconds <= 0 || seconds > 5) {
      notify('请填写策略 ID 和不超过 5 秒的自检时长'); return;
    }
    button.disabled = true;
    status.textContent = '正在启动本机接收探针并执行策略，请稍候……';
    try {
      var result = await api('/api/video/loopback-checks', {policy_id: policy, seconds: seconds});
      if (result.status === 'FAILED') {
        status.textContent = '自检失败：' + result.error + '；可能留下部分文件：' + result.partial_directory;
        return;
      }
      status.replaceChildren(document.createTextNode(
        (result.status === 'MATCHED' ? '已发送帧收发与 SEI 一致' : '自检未全部匹配') +
        '；发送 ' + result.frames_sent + ' 帧，一致 ' + result.frames_matched + ' 帧；首帧解码：' + result.probe_decode +
        '；运行结果：' + result.sender_summary.outcome + '。这不代表全部源帧已发送或目标设备已消费。'));
      ['result', 'sender', 'receiver', 'comparison'].forEach(function (name) {
        var link = document.createElement('a');
        link.href = '/api/video/loopback-checks/' + encodeURIComponent(result.check_id) + '/' + name;
        link.target = '_blank'; link.rel = 'noopener'; link.textContent = ' ' + name + ' 报告'; status.appendChild(link);
      });
    } catch (error) { status.textContent = '自检请求失败：' + error.message; }
    finally { button.disabled = false; }
  });
  document.getElementById('triggerSoftwareRun').addEventListener('click', async function () {
    try { await api('/api/video/software-runs/' + encodeURIComponent(activeRun) + '/trigger', {}); notify('手动触发已提交。'); }
    catch (error) { notify(error.message); }
  });
  document.getElementById('sendSoftwareEvent').addEventListener('click', async function () {
    try {
      await api('/api/video/software-runs/' + encodeURIComponent(activeRun) + '/event', {event: document.getElementById('softwareEvent').value});
      notify('模拟事件已提交。');
    } catch (error) { notify(error.message); }
  });
  [['pauseSoftwareRun', 'pause'], ['resumeSoftwareRun', 'resume']].forEach(function (item) {
    document.getElementById(item[0]).addEventListener('click', async function () {
      try {
        this.disabled = true;
        await api('/api/video/software-runs/' + encodeURIComponent(activeRun) + '/' + item[1], {});
      } catch (error) { notify(error.message); }
    });
  });
  document.getElementById('stopSoftwareRun').addEventListener('click', async function () {
    try {
      await api('/api/video/software-runs/' + encodeURIComponent(activeRun) + '/stop', {});
      document.getElementById('softwareRunStatus').textContent = '停止请求已提交，正在关闭并保存报告。';
      this.disabled = true;
    } catch (error) { notify(error.message); }
  });
  select.addEventListener('change', function () {
    list('pathHistory', []);
    chooseAsset().catch(function (e) {
      document.getElementById('assetInfo').textContent = '资源暂不可读取；如文件已移动，可在下方修复路径。';
      notify(e.message);
    });
  });
  document.getElementById('refreshAssets').addEventListener('click', function () { refreshAssets().catch(function (e) { notify(e.message); }); });
  document.getElementById('showFrame').addEventListener('click', function () { try { showFrame(); } catch (e) { notify(e.message); } });
  document.getElementById('preview').addEventListener('error', function () { if (asset) { notify('帧预览生成失败，请检查视频资源。'); } });
  document.getElementById('triggerKind').addEventListener('change', function (event) {
    var kind = event.target.value;
    document.getElementById('triggerLabel').hidden = kind === 'MANUAL';
    document.getElementById('triggerValue').placeholder = kind === 'MODEL_STEP' ? '例如：1000' : '例如：目标出现';
  });
  refreshAssets().catch(function (error) { notify(error.message); });
  api('/api/video/gazebo-config').then(function (config) {
    document.getElementById('gazeboAnnotationConfig').textContent = config.annotation_provider ?
      '已配置标注提供者：' + config.annotation_provider + '；其输出未经验证。' : '未配置实时标注提供者。';
  }).catch(function (error) { document.getElementById('gazeboAnnotationConfig').textContent = '标注配置查询失败：' + error.message; });
}());
