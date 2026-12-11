# 城市视觉注入示例场景

这是为图像注入软件开发而创建的 Gazebo Classic / SDFormat 1.6 示例，**不是实际飞行器、PX4 或动力学模型，也不是验收场景**。场景中摄像机安装在独立的运动学载体 `camera_carrier` 上，初始位置固定；它不会自行飞行，也没有连接现有 C 模型。后续可由任意类型的飞行模型适配器更新载体位姿，或把摄像机安装到实际模型上，但目前还没有这个适配器。

## 场景内容

- 400 m × 400 m 地面、7 条横向和 7 条纵向道路，带道路中心虚线。
- 72 栋分布在 36 个街区的建筑，高度 8～32 m；建筑有碰撞体和屋顶。
- 起降区标识、6 处障碍、4 个红白视觉目标板、30 棵简化树木。
- 采用固定几何体、纯色材质和内置光源，不依赖在线模型或纹理；共 832 个视觉元素、113 个碰撞体。没有行人、车辆动力学或天气传感器。
- 载体初始位置约为 `(-166, -166, 24)` m，朝东北方向；前向摄像机向下倾斜约 20°，水平视角约 80°，1280 × 720 RGB、目标频率 30 Hz。频率是配置值，不代表实际渲染性能。

`hil_city.sdf` 是不带 ROS 插件的基本场景；`hil_city_ros2.sdf` 增加 Gazebo Classic ROS 2 摄像机和状态插件，设计的话题为 `/hil/camera/image_raw`，实体状态服务位于 `/hil` 命名空间。插件具体行为与已安装的 Gazebo/ROS 2 版本有关，以上话题和服务尚未在本机运行验证。

## 生成与预览

两个 SDF 文件由同一源脚本生成，不能手动修改生成文件。默认拒绝覆盖；如需调整场景，修改生成脚本并显式重新生成：

```bash
runtime/python3.12/bin/python3 scripts/generate_gazebo_video_scene.py --replace-generated models/gazebo_video_scene/hil_city.sdf
runtime/python3.12/bin/python3 scripts/generate_gazebo_video_scene.py --ros2-camera --replace-generated models/gazebo_video_scene/hil_city_ros2.sdf
```

在已安装兼容 Gazebo Classic 的机器上，可尝试：

```bash
gazebo --verbose models/gazebo_video_scene/hil_city.sdf
```

当前模型运算机已将 Ubuntu 18.04 的 Gazebo 9 及其依赖隔离解包到项目 `runtime/gazebo9-local-J14KMf`，没有进行系统级软件包安装。可在项目目录分别打开两个终端：

```bash
# 第一个终端：后台显示环境运行场景；Ctrl+C 停止。
bash scripts/gazebo_video_scene.sh server

# 第二个终端：在本机桌面上打开场景窗口。
bash scripts/gazebo_video_scene.sh client
```

也可用 `bash scripts/gazebo_video_scene.sh server-fast` 启动可选的无阴影版本：建筑、道路、目标、碰撞体及相机参数不变，但画面不再包含阴影，不适合需要阴影真实性的算法验证。原 `server` 默认场景不变；需要指定其他 SDF 时，可对 `server` 设置 `HIL_GAZEBO_WORLD`。两种版本不能同时使用同一个 Gazebo master。当前机器上的一次短测及限制见项目 `artifacts/gazebo-no-shadows-network-71f85848/说明.md`；不能将短时约 29.1 fps 的发送平均值当作持续 30 fps 或实时达标证明。

查看相机话题及接收频率：

```bash
bash scripts/gazebo_video_scene.sh topic -i /gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image
bash scripts/gazebo_video_scene.sh topic -z /gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image -d 10
```

启动脚本默认使用独立的 Gazebo master 端口 11355，可用 `GAZEBO_MASTER_URI` 覆盖。路径迁移后可用 `HIL_GAZEBO_DIR` 指向隔离安装目录；该目录依赖当前 Ubuntu 18.04 系统环境，不是可直接搬到其他系统的完整安装包。启动时可能提示 Fuel 默认配置不存在，以及客户端在线模型库不可访问；当前场景不依赖在线模型。

## C 模型位姿桥（非实时联调）

项目提供 `video_injection.gazebo_pose_cli`：从已运行的本机 C 模型只读状态，将 NED 位置与 FRD→NED 姿态换算为 Gazebo ENU/FLU 位姿，设置指定载体。它以模型公共状态契约为准，不限定四旋翼；只有契约具备当前公共 13 项状态、对应单位和 1 ms 步长时才支持。会核对模型名称和配置版本；若模型提供构建契约摘要，还会核对摘要。旧模型未提供摘要时，内容绑定未验证。

可在命令行加 `--require-contract-digest`，或在模型机页面勾选“严格要求模型报告并匹配构建契约摘要”；这样模型未报告摘要或摘要与所选契约不同时，位姿桥在移动载体前拒绝启动。默认不启用，以兼容未报告摘要的旧模型；此时未报告摘要的模型会明确标记内容未验证。即使摘要匹配，也只证明模型报告的摘要与所选契约文件一致，不认证模型文件或运行环境完整性，也不证明时钟同步。

启动 Gazebo 和实际 C 模型后，例如（端口、契约及原点须对应正在运行的模型）：

```bash
runtime/python3.12/bin/python3 -m video_injection.gazebo_pose_cli \
  --model-port 9997 --contract artifacts/z_mission/model/hil_contract.json \
  --origin -166 -166 24 --interval 0.2 --seconds 10
```

`--origin` 是模型 NED 原点在 Gazebo 世界中的 ENU 位置，必须按场景和模型坐标选择；它不是把模型当前位置自动对齐到此处。默认载体为 `camera_carrier`，可用 `--entity` 指定。载体会跳到换算后的位置和姿态；停止桥后留在最后一次位置。位姿映射影响 Gazebo 画面，但不控制飞行模型。桥在启动时检查一次载体，之后复用常驻 Gazebo 原生发布器；`--interval` 是每次处理完成后额外等待的间隔，不保证固定频率或时延。在一次 0.2 秒间隔、2 秒的本机测试中发布了 10 次，不能据此认定实时性能。另一次在独立临时 C 模型上施加固定电机输入，模型下向位置从 0 变化到约 −2.51 m，载体读回高度约 32.12 m（场景原点高度 30 m）；前后采集的两帧 RGB 摘要不同。这说明本次模型、载体与画面均发生变化，但读回并非同一时刻，图像摘要不同也不能量化画面正确性或时延。发布回执只表示 Gazebo 发布调用返回，不是载体已应用或图像已更新的确认。位姿与图像没有严格时间绑定；模型暂停时保持来自模型的暂停状态，模型停止、版本变化或状态读取失败会退出。不要将其作为正式 HIL 同步或闭环控制接口。

已另外使用项目 `artifacts/generic_models/fixed_wing` 的固定翼生成代码和契约，在临时目录编译并启动独立非实时 C 核心，按固定翼契约配置控制字段，没有套用四电机输入。一次约 3 秒的位姿桥测试中，模型位置变化约 2.85 m，Gazebo 载体读回与最后发布位姿一致，运行前后相机 RGB 摘要不同。测试代码为 `tests/test_gazebo_pose.py` 中 `test_generated_fixed_wing_moves_actual_gazebo_carrier`；临时进程及模型已退出，测试输出未单独归档。该构建未自报契约摘要，因此只能核对模型名称和配置版本，不能认证契约内容绑定；前后图像和状态非同一时刻，也不证明图像精确对齐、跨机同步或固定翼控制算法正确。

另一次采用项目 MATLAB R2018b 标准构建流程在临时目录重新构建固定翼：运行时报告的契约摘要与所选文件一致；同名但内容修改的契约被严格模式拒绝，原契约在严格模式下成功驱动载体。旧版无摘要构建在严格模式被拒绝、默认兼容模式仍可运行。测试分别见 `tests/test_video_contract_binding.py` 和 `tests/test_gazebo_pose.py`；临时构建及输出未作为模型发布包保存。摘要来自运行时自报，不等于第三方认证或二进制完整性证明。

位姿发布器的源码是 `tools/gazebo_pose_writer.cpp`，当前隔离环境的产物名为 `gazebo_pose_writer-v2`；可用 `bash scripts/build_gazebo_camera_reader.sh --pose 新输出路径` 从源码构建，脚本拒绝覆盖既有文件。

## Gazebo 实时画面本机回环

`video_injection.gazebo_live_cli` 读取 Gazebo 原生 RGB 图像，转换为 YUV420P、编码 H.264，附加项目草案 SEI 后默认只向本机回环发送 RTP。**它使用 Gazebo 的仿真时间，不是模型时钟**；报告中的 `model_time_source` 和 SEI 中的 `clock_source` 明确标记为 `GAZEBO_SIM_TIME_NOT_MODEL`，现有 SEI 中名为 `model_sim_time_ns` 的兼容字段在此模式下也只是 Gazebo 时间。诊断模式允许跳过图像时隙，报告逐帧记录 `skipped_slots`，不能用于证明同步、实时性或实体注入。不会自动启动或停止模型。

在场景服务运行时，可分别在两个终端执行（报告路径需要不存在）：

```bash
runtime/python3.12/bin/python3 -m video_injection.receiver_probe_cli \
  --bind 127.0.0.1 --port 5004 --seconds 20 --decode-first --inspect-sei \
  --report /tmp/gazebo-receiver.json
```

```bash
runtime/python3.12/bin/python3 -m video_injection.gazebo_live_cli \
  --port 5004 --run-id gazebo-demo --seconds 10 --report /tmp/gazebo-sender.json
```

接收器先启动；等待其 20 秒观察结束后，可检查接收报告的 `decode.status`，以及两份报告里的帧和 SEI。再次运行应使用新报告路径。`--fps` 是选帧目标，不代表实际输出达到该频率。图像只能是当前场景的 1280×720 紧密 RGB8；系统需要 FFmpeg、`libswscale.so.4` 和项目隔离 Gazebo。原生相机读取器源码为 `tools/gazebo_camera_reader.cpp`，目前编译产物位于隔离 Gazebo 目录；本机隔离开发头文件位于 `runtime/gazebo9-dev-4BhAZn`。可用 `bash scripts/build_gazebo_camera_reader.sh 新输出路径` 重新构建，该脚本拒绝覆盖现有文件；启动脚本默认使用隔离 Gazebo 目录内的 `gazebo_camera_reader-v2`。

读取器的 Gazebo 回调只保留最新待发送帧，独立写出以减少慢接收端堵塞相机话题；慢接收时允许丢弃中间帧。已经开始写入管道的帧无法撤回，恢复读取时可能先收到这一帧旧画面，也不保证其他传输环节没有排队。一项本机试验中，将其中一个订阅者暂停读取 3 秒，另一个新订阅者仍可接收；暂停的订阅者读完一帧旧数据后，下一帧追上新订阅者的 Gazebo 时间。该现象不是端到端延迟保证。

`gazebo_raw_cli` 可将带 Gazebo 时间戳的 RGB 原始帧写到标准输出；`gazebo_live_cli --input-stdin` 可以从标准输入接收相同格式，供 SSH 等受控通道传输。流正常结束时发送明确的结束标记；若在标记之前断流，或接收时长到期仍未收到标记，接收端报告故障。流还支持模型暂停心跳；发送端和接收端须使用同一版本，旧版不支持这些控制标记，不能混用。后者可显式同时提供 `--network-destination`、`--network-source`、`--output-interface` 进行单播网络联调，否则只能输出至本机回环。**SSH 内的原始帧受 SSH 保护，但 RTP 不加密、不认证，仅可用于允许联调的隔离网络。**接收候选代码已部署在注入机的独立目录 `/home/user/hil-gazebo-candidate-MLhj0p`；一次未接入模型时钟的跨机测试结果见项目 `artifacts/gazebo-network-trial-TNSDcr`。原始帧 1280×720 RGB 每帧约 2.76 MB，长期带宽与 CPU 负载仍需现场测量。

原始帧源可选 `--model-port 本机C核心端口`，每次发送前读取真实 C 核心状态：`RUNNING` 才发送新帧，`PAUSED` 时丢弃帧，状态不可读、模型停止、版本变化或步号回退则故障退出。未指定时没有模型状态门控；此选项只影响 `gazebo_raw_cli`，不影响直接使用摄像机的 `gazebo_live_cli`。一次独立的真实 C 模型与 Gazebo 组合测试验证了暂停时不产生帧、恢复后继续产生帧。

启用该选项后，帧源还会将**读取图像之后**获得的本机模型状态原始回执、回执 SHA-256、模型步号、配置版本和本机单调时钟观察时间随图像传递；接收端检查帧标识与回执摘要，将其作为 `model_observation` 原样放入 SEI。该观察明确标记 `AFTER_FRAME_READ_NOT_SYNCHRONIZED` 和 `synchronization_qualified=false`；它不证明观察状态是渲染或成像时刻的状态，不改变 `model_sim_time_ns` 的 Gazebo 时间含义，也不会让 Simulink 块的状态有效标志变为真。逐帧原始回执包含模型状态，会随 RTP 明文传播，报告和网络须按现场数据安全要求管理。由于帧流增加观察记录，**启用门控的发送端和接收端都必须使用支持该记录的新版本**；旧版接收端会拒绝新记录，不能混用。

新版接收候选包已放入注入机独立目录 `/home/user/hil-gazebo-observation-T792Zl`，尚未切换既有管理服务。一次真实模型、Gazebo、注入机与演示算法的跨机短时测试中，25 帧的模型观察回执摘要和 SEI 摘要均核对一致；证据见项目 `artifacts/gazebo-observation-network-8Nal7A/说明.md`。此记录没有获得正式模型契约摘要，也没有证明跨机同步或算法正确性。

后续使用独立 Simulink 测试模型接收了带模型观察记录的一帧真实跨机视频；Simulink 输出的 SEI、模型回执摘要与发送报告一致，状态有效标志仍为 false。证据见项目 `artifacts/gazebo-observation-simulink-rBeHhM/说明.md`；这不是用户飞行模型闭环，也没有将观察值升级为同步状态。

此门控是逐帧非实时轮询，只能反映读取到的状态：读取后状态仍可能变化，已在传输中的帧无法撤回，短暂的暂停和恢复也可能漏检。它没有将 Gazebo 图像时间映射为模型时间，不代表同步或硬件资格。暂停期间只要 Gazebo 仍持续生成画面，发送端约每秒发送一次暂停心跳；接收端记录 `SOURCE_PAUSED`，看到恢复后的首帧时记录 `SOURCE_RESUMED`，不会把心跳当成图像。接收端连续 10 秒收不到图像或暂停心跳仍会故障退出。发送和接收的 `--seconds` 都包含暂停时间；若到期时流未正常结束，接收端仍报故障。独立真实 C 模型和 Gazebo 组合中，曾验证暂停约 11.5 秒后恢复发送；这不是跨机或硬件同步验证。

跨机联调可使用 `video_injection.gazebo_ssh_cli` 管理本机帧源与 SSH 远端编码器：必须先在注入机另行部署同一版本软件，并在模型机启动 RTP 接收端；该命令不会自动部署、修改或重启注入机服务。原始帧走 SSH，注入机发出的 RTP 不加密且不认证，仅在允许联调的隔离网络使用。下面路径是示例，须替换为实际已部署目录、解释器和新的远端报告路径：

可选实时标注：`gazebo_ssh_cli` 增加 `--annotation-provider 模块:函数`，或由管理服务启动者添加 `--gazebo-annotation-provider 模块:函数`；默认关闭。提供者代码在模型机执行，必须事先由操作员信任并安装到该 Python 环境。函数接收 `(gazebo_time_ns, rgb_bytes)`，RGB 为紧密排列的 1280×720 RGB8，返回标注列表；每项为 `{"label":"名称"}`，可选 `bounding_box`，其 `x`、`y`、`width`、`height` 为原图像像素中的整数坐标。每帧最多 32 项，序列化后不超过 4096 字节。空列表表示提供者明确提供了空结果，与未配置提供者不同。

帧流会将标注、提供者名称、Gazebo 时间和原始 RGB 摘要绑定，注入机校验后将它们写入该帧 SEI；`annotation_status=PROVIDER_SUPPLIED_NOT_VERIFIED` 明确表示标注正确性未验证。回调在采集流程中同步执行，耗时可能导致丢帧，不能用于模型实时线程。提供者、场景与被测算法之间的独立性由试验方保证；本项目测试用的固定目标框仅为协议测试，并非真实目标真值。此扩展需要两端使用支持该帧标注消息的版本，旧注入机候选不兼容；未配置时继续发送原有帧流。

通过 SSH 启用提供者时，启动器会先在注入机只读检查所需帧接口，候选版本不兼容时在启动帧流前报错；这不是完整兼容性或安全性认证。提供者的普通 Python 标准输出会转至标准错误，但代码仍不得直接写入文件描述符 1 或让子进程继承并写入该描述符，否则可能破坏二进制帧流；日志应写标准错误。

模型机视频管理页面的“Gazebo 跨机联调”也可分别控制位姿桥和跨机发送；“模型端视频接收”已监听后，可在发送页显式复制其地址、实际端口和试验 ID。回环地址不可作为远端注入机的目标。接口与真实模型、注入机、演示算法的联合验证及限制见项目 `artifacts/gazebo-managed-network-45f6993e/说明.md`。

页面启动的跨机发送结束后，管理服务将本机运行摘要保存到数据库旁的 `video_gazebo_runs/<运行 ID>/summary.json`，并尝试只读获取注入机的本次发送报告，保存为 `sender.json`。报告最大 16 MiB；获取失败不会改变发送进程的退出状态，原因记录在摘要中。可在“视频运行报告”按试验 ID 查询；服务重启后已保存的报告仍可查看，运行中被强制中断的任务不保证生成摘要。该副本不删除或修改远端报告，摘要中的进程成功也不代表接收完整、硬件同步或算法已使用视频。

```bash
runtime/python3.12/bin/python3 -m video_injection.gazebo_ssh_cli \
  --ssh-target user@192.168.100.154 --control-socket /tmp/hil-image-ssh-1000 \
  --remote-dir /home/user/已部署目录 \
  --remote-python /home/user/已部署Python/bin/python3 \
  --remote-report /home/user/新报告.json \
  --source 192.168.100.154 --interface eno1 --destination 192.168.100.181 \
  --port 5004 --run-id gazebo-network-demo --seconds 10 --model-port 9997
```

不需要模型状态门控时可省略 `--model-port`；有运行模型时应填写实际端口。启动器检查本机源及 SSH 远端命令的退出码；双方正常退出也不证明视频目标已消费或同步合格。本机启动器收到 SIGTERM 或 Ctrl+C 时会尝试结束并等待其帧源和 SSH 直接子进程；已用实际本机子进程验证 SIGTERM 清理，但未证明所有异常情况下的后代进程或远端进程退出。手工中断或 SSH 断开后，仍应在远端核查进程和报告。该启动器已完成一次真实 Gazebo 帧经 SSH 到注入机编码、再经 RTP 返回模型机的短时测试；该次未启用模型状态门控，也没有证明跨机时钟同步或硬件资格。

后续一次使用独立真实 C 模型、位姿桥及模型状态门控进行跨机短时联调，收发探针的 49 帧内容和 SEI 摘要一致，详见项目 `artifacts/gazebo-model-network-BztSqv/说明.md`。此次未保存逐帧模型状态观察，仍使用 Gazebo 仿真时间，不能证明图像与模型步号对齐或目标算法消费。

另一次将跨机画面送入模型侧 Python 接收与演示处理函数，30 帧均已处理并与发送 SEI 摘要对照，详见项目 `artifacts/gazebo-algorithm-network-JokCht/说明.md`。演示函数只计算亮度平均值，不是正式视觉算法；图像仍使用 Gazebo 时间，没有回写模型结果，不能证明目标算法或模型闭环完成。

另一次在模型机运行独立 Simulink 测试模型：真实 Gazebo 图像经注入机编码、RTP 返回及本机 TCP 交付后，`HilVideoReceiver` 输出了一个有效帧，其 SEI 摘要与收发报告一致。详见项目 `artifacts/gazebo-simulink-network-LMjgSn/说明.md`；未改动用户飞行模型，单帧 SEI 标识 Gazebo 时间、无匹配飞参，不能据此认定正式模型集成或实时同步完成。

ROS 2 版还需要版本匹配的 `gazebo_ros`、`gazebo_plugins` 和消息包。使用 ROS 初始化插件启动是待现场验证的集成方式，例如：

```bash
gazebo --verbose -s libgazebo_ros_init.so models/gazebo_video_scene/hil_city_ros2.sdf
```

系统运行中可使用 `ros2 topic list`、`ros2 service list` 核实实际名称和图像；不要把期望名称当作实测结果。项目的 `video_injection.ros2_live_cli` 除图像及 `/clock` 外还需要模型侧发布包含 `epoch` 和运行状态的自定义话题；**本场景未实现该发布端**。ROS 时钟发布频率、QoS、图像时间戳、复位次序及位姿与图像对齐均须现场验证，不能仅凭场景配置宣称同步。

## 当前验证与限制

本机已用隔离版 Gazebo 9 和虚拟显示运行基本场景，确认相机的 Gazebo 原生 `gazebo.msgs.ImageStamped` 话题持续产生数据。在一次约 10 秒的订阅测试中，1280×720 图像的接收速率大致为 8～10 Hz，未达到场景设置的 30 Hz；这是当时环境下的粗测，并非性能保证。用户已在桌面看到场景。独立场景中，真实生成 C 模型的受控垂直运动已带动载体改变高度，运动前后的相机帧也不同；其他模型、复杂轨迹及严格时序未验证。实际渲染图像已在短时跨机测试中由注入机编码并返回模型机解码，但该诊断只使用 Gazebo 时钟。ROS 2 及插件仍未安装，尚未验证 ROS 图像或图像与模型时间同步。场景的视觉元素较多，如性能不足，应按实测简化而非宣称达到实时。

解析器使用方法（机器已安装 `libsdformat6-dev` 和编译器时）：

```bash
g++ -std=c++11 tools/validate_video_scene_sdf.cpp $(pkg-config --cflags --libs sdformat) -o /tmp/validate_video_scene_sdf
/tmp/validate_video_scene_sdf models/gazebo_video_scene/hil_city.sdf
/tmp/validate_video_scene_sdf models/gazebo_video_scene/hil_city_ros2.sdf
```

系统包的 `pkg-config` 名称可能随版本变化；解析成功只说明该解析器接受文件，并不证明插件、渲染或真实模型同步可用。Gazebo Classic 在 2025 年停止维护，此场景是针对当前环境的兼容草案，正式部署版本须单独确认。
