"""使用 Firefox 驱动真实网页、HTTP 服务和本地 UDP 回环。"""

import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import tempfile
import time
import unittest

from video_injection.management_http import VideoManagementServer


class VideoBrowserTests(unittest.TestCase):
    @unittest.skipUnless(Path("/usr/lib/firefox/firefox").is_file(), "需要本机 Firefox")
    def test_annotation_and_software_run_forms(self):
        with tempfile.TemporaryDirectory(prefix="hil-video-browser-") as directory:
            root = Path(directory)
            evidence = Path(__file__).resolve().parents[1] / "artifacts/gazebo-observation-network-8Nal7A"
            sender_dir = root / "video_gazebo_runs" / ("a" * 32)
            target_dir = root / "video_target_runs" / ("b" * 32)
            sender_dir.mkdir(parents=True)
            target_dir.mkdir(parents=True)
            shutil.copyfile(evidence / "sender.json", sender_dir / "sender.json")
            for name in ("receiver.json", "algorithm.jsonl", "summary.json"):
                shutil.copyfile(evidence / "target" / name, target_dir / name)
            video = root / "video.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "3", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(video)), check=True, capture_output=True)
            moved = root / "moved.mp4"
            shutil.copyfile(video, moved)
            raw = root / "source.raw"
            raw.write_bytes(b"\x10" * (64 * 48 * 3 // 2 * 2))
            trigger_key = root / "trigger.key"
            trigger_key.write_bytes(b"actual-test-key-32-bytes-minimum!!")
            profile = root / "profile"
            profile.mkdir()
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                marionette_port = probe.getsockname()[1]
            (profile / "user.js").write_text('user_pref("marionette.port", {});\n'.format(marionette_port))
            server = VideoManagementServer(root / "video.sqlite", algorithm_processor="tests.video_algorithm_fixture:mean_luma")
            server_thread = server.serve_in_thread()
            serial_ports = [os.openpty(), os.openpty()]
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(5)
                browser = subprocess.Popen(("/usr/lib/firefox/firefox", "--headless", "--no-remote", "--profile",
                                            str(profile), "--marionette", "about:blank"),
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + 20
                    while True:
                        try:
                            connection = socket.create_connection(("127.0.0.1", marionette_port), timeout=1)
                            break
                        except OSError:
                            if browser.poll() is not None or time.monotonic() >= deadline:
                                self.fail("Firefox 自动化接口未就绪")
                            time.sleep(0.1)
                    with connection, connection.makefile("rb") as stream:
                        connection.settimeout(100)

                        def read_message():
                            length = bytearray()
                            while (char := stream.read(1)) != b":":
                                if not char:
                                    raise EOFError("Firefox 自动化连接已关闭")
                                length.extend(char)
                            return json.loads(stream.read(int(length)))

                        read_message()
                        def command(number, name, parameters):
                            payload = json.dumps([0, number, name, parameters]).encode()
                            connection.sendall(str(len(payload)).encode() + b":" + payload)
                            response = read_message()
                            self.assertIsNone(response[2], response)
                            return response[3]

                        command(1, "WebDriver:NewSession", {"capabilities": {"alwaysMatch": {}}})
                        command(4, "WebDriver:SetTimeouts", {"script": 90000})
                        command(2, "WebDriver:Navigate", {"url": "http://{}:{}/video".format(*server.address)})
                        script = """
const done = arguments[arguments.length - 1];
const [path, port, moved, rawPath, primarySerial, secondarySerial, triggerKey] = arguments;
const wait = async (predicate) => {
  for (let i = 0; i < 250; i++) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error('等待页面结果超时: ' + document.getElementById('message').textContent +
    '；Gazebo 状态：' + document.getElementById('gazeboRunStatus').textContent);
};
const submit = form => form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
(async () => {
  if (document.querySelector('[data-view="resources"]').hidden || !document.querySelector('[data-view="policies"]').hidden) {
    throw new Error('默认页面未按功能分区');
  }
  document.querySelector('[data-nav="hardware"]').click();
  await wait(() => !document.querySelector('[data-view="hardware"]').hidden);
  document.getElementById('refreshHardware').click();
  await wait(() => document.getElementById('hardwareSummary').textContent.includes('基础软件检查'));
  if (!document.getElementById('hardwareNetworks').textContent.includes('lo')) throw new Error('本机网卡清单缺失');
  document.querySelector('[data-nav="policies"]').click();
  await wait(() => !document.querySelector('[data-view="policies"]').hidden);
  if (!document.querySelector('[data-view="resources"]').hidden) throw new Error('切换页面后旧页面仍可见');
  document.querySelector('[data-nav="target"]').click();
  await wait(() => !document.querySelector('[data-view="target"]').hidden);
  if (!document.getElementById('targetRunForm') || !document.getElementById('stopTargetRun').disabled) {
    throw new Error('模型端接收页面缺少表单或初始停止状态错误');
  }
  if (!document.querySelector('#targetRunForm input[name="backup_source"]')) throw new Error('缺少备用发送源配置');
  const targetForm = document.getElementById('targetRunForm');
  targetForm.elements.mode.value = 'algorithm'; targetForm.elements.bind.value = '127.0.0.1';
  targetForm.elements.port.value = '0'; targetForm.elements.run_id.value = 'BROWSER-TARGET';
  targetForm.elements.seconds.value = '20'; targetForm.elements.decoder.value = 'native57';
  targetForm.elements.acknowledge.checked = true; submit(targetForm);
  await wait(() => document.getElementById('targetRunStatus').textContent.includes('已监听'));
  document.querySelector('[data-nav="gazebo"]').click();
  await wait(() => !document.querySelector('[data-view="gazebo"]').hidden);
  if (!document.getElementById('gazeboRunForm') || !document.getElementById('stopGazeboRun').disabled ||
      !document.getElementById('gazeboPoseForm') || !document.getElementById('stopGazeboPose').disabled) {
    throw new Error('Gazebo 联调页面缺少表单或初始停止状态错误');
  }
  if (!document.getElementById('triggerGazeboRun').disabled || !document.getElementById('pauseGazeboRun').disabled ||
      !document.getElementById('resumeGazeboRun').disabled || !document.getElementById('externalStopGazeboRun').disabled) throw new Error('Gazebo 控制按钮初始状态错误');
  if (!document.querySelector('#gazeboPoseForm input[name="require_contract_digest"]') ||
      document.querySelector('#gazeboPoseForm input[name="require_contract_digest"]').checked) {
    throw new Error('位姿桥摘要严格检查开关缺失或默认状态错误');
  }
  const gazeboForm = document.getElementById('gazeboRunForm');
  if (!gazeboForm.elements.camera_geometry || gazeboForm.elements.camera_geometry.checked) {
    throw new Error('相机几何开关缺失或默认开启');
  }
  gazeboForm.elements.ssh_target.value = 'nobody@127.0.0.1';
  gazeboForm.elements.remote_dir.value = '/tmp'; gazeboForm.elements.remote_python.value = '/usr/bin/python3';
  gazeboForm.elements.source.value = '127.0.0.1'; gazeboForm.elements.destination.value = '127.0.0.1';
  gazeboForm.elements.interface.value = 'lo'; gazeboForm.elements.run_id.value = 'BROWSER-GEOMETRY';
  gazeboForm.elements.seconds.value = '0.1'; gazeboForm.elements.camera_geometry.checked = true;
  gazeboForm.elements.acknowledge.checked = true; submit(gazeboForm);
  await wait(() => document.getElementById('gazeboRunStatus').textContent.includes('不支持相机几何扩展或无法访问'));
  gazeboForm.elements.camera_geometry.checked = false;
  gazeboForm.elements.trigger_enable.checked = true;
  gazeboForm.elements.trigger_bind.value = '127.0.0.1';
  gazeboForm.elements.trigger_key_path.value = '/tmp/test-key';
  gazeboForm.elements.trigger_client_id.value = 'controller';
  gazeboForm.elements.trigger_control.checked = true;
  gazeboForm.elements.trigger_acknowledge.checked = true;
  submit(gazeboForm);
  await wait(() => document.getElementById('gazeboRunStatus').textContent.includes('不支持 Gazebo 实时外部触发或无法访问'));
  gazeboForm.elements.trigger_enable.checked = false;
  gazeboForm.elements.sampled_state_enable.checked = true;
  gazeboForm.elements.sampled_state_model.checked = true;
  gazeboForm.elements.sampled_paired_enable.checked = true;
  submit(gazeboForm);
  await wait(() => document.getElementById('gazeboRunStatus').textContent.includes('不支持 Gazebo 采样状态或无法访问'));
  if (document.getElementById('useTargetForGazebo').disabled) throw new Error('接收监听后无法复制参数');
  document.getElementById('useTargetForGazebo').click();
  if (!document.getElementById('message').textContent.includes('回环地址')) throw new Error('未阻止复制跨机不可达的回环地址');
  document.getElementById('stopTargetRun').click();
  await wait(() => document.getElementById('stopTargetRun').disabled);
  if (!document.getElementById('useTargetForGazebo').disabled) throw new Error('接收停止后仍能复制过期参数');
  document.querySelector('[data-nav="sshfile"]').click();
  await wait(() => !document.querySelector('[data-view="sshfile"]').hidden);
  if (!document.getElementById('sshFileRunForm') || !document.getElementById('stopSshFileRun').disabled) {
    throw new Error('文件跨机联调页面缺少表单或初始停止状态错误');
  }
  const sshFile = document.getElementById('sshFileRunForm');
  if (!document.getElementById('triggerSshFileRun').disabled || !sshFile.elements.external_enable ||
      sshFile.elements.external_enable.checked) throw new Error('文件视频外部触发入口初始状态错误');
  if (!sshFile.elements.clock_only || sshFile.elements.clock_only.checked) {
    throw new Error('轻量时钟开关缺失或默认开启');
  }
  sshFile.elements.ssh_target.value = 'nobody@127.0.0.1';
  sshFile.elements.remote_dir.value = '/tmp'; sshFile.elements.remote_python.value = '/usr/bin/python3';
  sshFile.elements.remote_db.value = '/tmp/no-video.sqlite'; sshFile.elements.remote_report_dir.value = '/tmp';
  sshFile.elements.policy.value = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
  sshFile.elements.source.value = '192.0.2.1'; sshFile.elements.destination.value = '192.0.2.2';
  sshFile.elements.interface.value = 'test0'; sshFile.elements.port.value = '5004';
  sshFile.elements.model_port.value = '9'; sshFile.elements.seconds.value = '1';
  sshFile.elements.clock_only.checked = true; sshFile.elements.acknowledge.checked = true;
  submit(sshFile);
  await wait(() => document.querySelector('#sshFileRunStatus a'));
  const sshSummary = await (await fetch(document.querySelector('#sshFileRunStatus a').href)).json();
  if (sshSummary.clock_only !== true || sshSummary.state !== 'FAILED') {
    throw new Error('轻量时钟选择未保存到真实运行摘要');
  }
  document.querySelector('[data-nav="resources"]').click();
  await wait(() => !document.querySelector('[data-view="resources"]').hidden);
  const raw = document.getElementById('rawImportForm');
  raw.elements.path.value = rawPath; raw.elements.width.value = '64'; raw.elements.height.value = '48';
  raw.elements.pixel_format.value = 'yuv420p'; raw.elements.fps.value = '25';
  raw.elements.operator.value = '浏览器试验员'; submit(raw);
  await wait(() => document.getElementById('message').textContent.includes('RAW 离线导入并登记完成'));
  if (!document.querySelector('#rawImportStatus a').getAttribute('href').startsWith('/api/video/raw-imports/')) {
    throw new Error('RAW 来源记录链接缺失');
  }
  if (!document.getElementById('assetInfo').textContent.includes('64×48') ||
      !document.getElementById('assetInfo').textContent.includes('2 帧')) throw new Error('RAW 资源未选中');
  const register = document.getElementById('registerForm');
  register.elements.path.value = path; register.elements.operator.value = '浏览器试验员'; submit(register);
  await wait(() => document.getElementById('message').textContent.includes('视频检查并登记完成'));
  if (!document.getElementById('assetInfo').textContent.includes('平均帧率 30/1 fps') ||
      !document.getElementById('assetInfo').textContent.includes('视频流时长 0.100 秒')) {
    throw new Error('视频帧率或时长未显示');
  }
  if (!document.getElementById('assetInfo').textContent.includes('模块未执行病毒扫描')) throw new Error('缺少安全提示');
  const relink = document.getElementById('relinkForm');
  relink.elements.path.value = moved; relink.elements.operator.value = '维护人'; submit(relink);
  await wait(() => document.getElementById('message').textContent.includes('资源路径已修复'));
  if (!document.getElementById('pathHistory').textContent.includes('维护人')) throw new Error('路径记录未显示');
  const normalize = document.getElementById('normalizeForm');
  normalize.elements.operator.value = '浏览器试验员'; submit(normalize);
  await wait(() => document.getElementById('message').textContent.includes('离线转换并登记完成'));
  if (!document.querySelector('#normalizeStatus a').getAttribute('href').startsWith('/api/video/normalizations/')) {
    throw new Error('转换来源记录链接缺失');
  }
  const annotation = document.getElementById('annotationForm');
  annotation.elements.label.value = '目标'; annotation.elements.phase.value = '巡航';
  annotation.elements.operator.value = '浏览器试验员'; annotation.elements.category.value = '飞机';
  annotation.elements.box_x.value = '2'; annotation.elements.box_y.value = '3';
  annotation.elements.box_width.value = '10'; annotation.elements.box_height.value = '12';
  submit(annotation);
  await wait(() => document.getElementById('message').textContent === '标注已保存。');
  const policy = document.getElementById('policyForm');
  policy.elements.run_id.value = 'BROWSER'; policy.elements.model_version.value = 'M1';
  policy.elements.scene_version.value = 'S1'; policy.elements.operator.value = '浏览器试验员'; submit(policy); submit(policy);
  await wait(() => document.getElementById('message').textContent.includes('策略已保存，ID：'));
  const policyId = document.getElementById('message').textContent.match(/[0-9a-f]{32}/)[0];
  if (!document.getElementById('policyStatus').textContent.includes(policyId)) throw new Error('策略表单旁缺少保存结果');
  if (document.querySelector('#softwareRunForm [name="policy_id"]').value !== policyId) throw new Error('策略未自动填入自检');
  const savedPolicies = await fetch('/api/video/policies?run_id=BROWSER').then(r => r.json());
  if (savedPolicies.length !== 1) throw new Error('重复点击产生了重复策略');
  const algorithm = document.getElementById('algorithmRunForm');
  algorithm.elements.policy_id.value = policyId; algorithm.elements.model_port.value = '1'; submit(algorithm);
  await wait(() => document.getElementById('algorithmRunStatus').textContent.includes('失败'));
  const single = document.getElementById('singleFrameForm');
  single.elements.policy_id.value = policyId; single.elements.port.value = port; submit(single);
  await wait(() => document.getElementById('singleFrameStatus').textContent.includes('本机发送完成'));
  if (!document.querySelector('#singleFrameStatus a').getAttribute('href').startsWith('/api/video/single-frames/')) {
    throw new Error('单帧报告链接缺失');
  }
  const run = document.getElementById('softwareRunForm');
  run.elements.policy_id.value = policyId; run.elements.port.value = port;
  if (run.elements.external_enable.checked || run.elements.external_enable_control.checked) {
    throw new Error('外部监听或控制默认开启');
  }
  run.elements.seconds.value = '5'; run.elements.manual.checked = false;
  run.elements.external_enable.checked = true; run.elements.external_key_path.value = triggerKey;
  run.elements.external_client_id.value = 'browser-test'; run.elements.external_enable_control.checked = true;
  run.elements.external_acknowledge.checked = true; submit(run);
  await wait(() => document.getElementById('softwareRunStatus').textContent.includes('外部监听：UDP 127.0.0.1:'));
  document.getElementById('stopSoftwareRun').click();
  await wait(() => document.getElementById('softwareRunStatus').textContent.includes('进程已结束'));
  run.elements.external_enable.checked = false; run.elements.external_enable_control.checked = false;
  run.elements.external_acknowledge.checked = false;
  document.getElementById('loopbackCheck').click();
  await wait(() => document.querySelectorAll('#loopbackStatus a').length === 4);
  if (!document.getElementById('loopbackStatus').textContent.includes('已发送帧收发与 SEI 一致')) {
    throw new Error('本机收发自检未匹配：' + document.getElementById('loopbackStatus').textContent);
  }
  run.elements.seconds.value = '5'; run.elements.manual.checked = false; submit(run);
  await wait(() => !document.getElementById('triggerSoftwareRun').disabled);
  document.getElementById('triggerSoftwareRun').click();
  await wait(() => document.getElementById('softwareRunStatus').textContent.includes('进程已结束'));
  const firstStatus = document.getElementById('softwareRunStatus').textContent;
  policy.elements.loop.checked = true; submit(policy);
  await wait(() => document.getElementById('message').textContent.includes('策略已保存，ID：') &&
                   !document.getElementById('message').textContent.includes(policyId));
  run.elements.policy_id.value = document.getElementById('message').textContent.match(/[0-9a-f]{32}/)[0];
  run.elements.seconds.value = '30'; run.elements.manual.checked = true; submit(run);
  await wait(() => !document.getElementById('pauseSoftwareRun').disabled);
  document.getElementById('pauseSoftwareRun').click();
  await wait(() => !document.getElementById('resumeSoftwareRun').disabled);
  document.getElementById('resumeSoftwareRun').click();
  await wait(() => !document.getElementById('pauseSoftwareRun').disabled);
  document.getElementById('stopSoftwareRun').click();
  await wait(() => document.getElementById('softwareRunStatus').textContent.includes('软件运行状态：STOPPED'));
  const field = document.getElementById('fieldRunForm');
  field.elements.policy_id.value = run.elements.policy_id.value;
  field.elements.primary.value = primarySerial; field.elements.secondary.value = secondarySerial;
  field.elements.port.value = port; field.elements.seconds.value = '30'; field.elements.manual.checked = true;
  field.elements.operator.value = '浏览器现场操作员'; field.elements.acknowledge.checked = true; submit(field);
  await wait(() => document.getElementById('fieldRunStatus').textContent.includes('WAITING_DRAFT_SYNC'));
  document.getElementById('stopFieldRun').click();
  await wait(() => document.getElementById('fieldRunStatus').textContent.includes('进程结束：STOPPED'));
  const reports = document.getElementById('reportsForm');
  reports.elements.run_id.value = 'BROWSER'; submit(reports);
  await wait(() => Array.from(document.querySelectorAll('#reports a')).some(a => a.textContent.includes('本机收发自检')));
  if (!Array.from(document.querySelectorAll('#reports a')).some(a => a.textContent.includes('单帧联调'))) {
    throw new Error('单帧报告未列入历史');
  }
  if (!Array.from(document.querySelectorAll('#reports a')).some(a => a.textContent.includes('RS422 草案联调'))) {
    throw new Error('现场联调报告未列入历史');
  }
  const compare = document.getElementById('liveCompareForm');
  compare.elements.gazebo_report_id.value = 'a'.repeat(32);
  compare.elements.target_report_id.value = 'b'.repeat(32); submit(compare);
  await wait(() => document.getElementById('liveCompareStatus').textContent.includes('OBSERVED_RECORDS_MATCH'));
  if (!document.getElementById('liveCompareStatus').textContent.includes('源播放完整性：未验证')) {
    throw new Error('实时源完整性提示缺失');
  }
  if (!document.querySelector('#liveCompareStatus a').href.includes('/api/video/live-comparisons/')) {
    throw new Error('实时源对照报告链接缺失');
  }
  return {status: firstStatus, stopped: document.getElementById('softwareRunStatus').textContent,
          annotation: document.getElementById('annotations').textContent,
          reportLink: document.querySelector('#reports a').getAttribute('href')};
})().then(done).catch(error => done({error: String(error)}));
"""
                        result = command(3, "WebDriver:ExecuteAsyncScript", {"script": script,
                                         "args": [str(video), receiver.getsockname()[1], str(moved), str(raw),
                                                  os.ttyname(serial_ports[0][1]), os.ttyname(serial_ports[1][1]), str(trigger_key)],
                                         "scriptTimeout": 30000})
                        self.assertNotIn("error", result["value"], result)
                        self.assertIn("软件运行状态：COMPLETED", result["value"]["status"])
                        self.assertIn("软件运行状态：STOPPED", result["value"]["stopped"])
                        self.assertIn('"width":10', result["value"]["annotation"])
                        self.assertTrue(result["value"]["reportLink"].startswith('/api/video/software-reports/'))
                        self.assertGreater(len(receiver.recv(2048)), 12)
                finally:
                    browser.terminate()
                    browser.wait(timeout=10)
                    server.close()
                    server_thread.join(timeout=5)
                    for master, slave in serial_ports:
                        os.close(master)
                        os.close(slave)


if __name__ == "__main__":
    unittest.main()
