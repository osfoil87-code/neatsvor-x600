# MOTORS.md — моторы и шасси Neatsvor X600 Pro (только чтение)

## Канал R328 ↔ GD32 (шасси)

- **UART `/dev/ttyS2`, 115200 8N1** (конфиг `system.yml`: `Chassis{port:2,baud:115200}` и
  `/usr/bvrobot/conf/devdriver.yml`).
- **Владелец порта: процесс `bvrobot`** (подтверждено: `/proc/<pid>/fd` → `/dev/ttyS2`).
- MCU шасси — GigaDevice GD32F330 (в версиях фигурирует как «STM32 v1.0»).

## Карта команд шасси (из `bvrobot`)

Высокоуровневый конечный автомат `BvHsm` принимает команды `Ctrl_*` (лог `chassis.cpp:UpdateCmdData`,
`cha_cmd,[<num>:Ctrl_<Name>]`). Наблюдались вживую: `17:Ctrl_Standby`, `20:Ctrl_Stop`,
а также `Ctrl_Recharge`/док при возврате. Полный перечень (строки enum в бинаре):

- Движение/уборка: `Ctrl_SmartClean`, `Ctrl_RoomClean`, `Ctrl_RectClean`, `Ctrl_SpotClean`,
  `Ctrl_EdgeClean`, `Ctrl_TargetClean`, `Ctrl_MopClean`, `Ctrl_Explore`, `Ctrl_StartWork`,
  `Ctrl_StartUp`, `Ctrl_PauseOrStart`, `Ctrl_ContinueClean`.
- Остановка/док: `Ctrl_Stop`, `Ctrl_Standby`, `Ctrl_PauseWork`, `Ctrl_GoHome`, `Ctrl_Recharge`.
- Ручное вождение: `Ctrl_MoveFront/Back/Left/Right/Stop`.
- Вентилятор/бак: `Ctrl_FanQuiet/Normal/Strong/Max/Pause`, `Ctrl_TankSlow/Middle/Fast/Stop`.
- Прочее: `Ctrl_DustDisposal`, `Ctrl_SelfClean`, `Ctrl_DryMop`, `Ctrl_CleanMop`, `Ctrl_ClearMap`,
  `Ctrl_ForbiddenZone`, `Ctrl_VirtualWall`, `Ctrl_ChildLock`, `Ctrl_VoiceSwitch`, `Ctrl_VolumeSet`.

## Нижний уровень — драйвер `dev::`

Функции прямого управления моторами (символы в `bvrobot`):

- **`dev::Controller::wheel_pwm_ctrl(bool, double, double)`** — ШИМ колёс: два значения
  (левое/правое) → **скорость колёс регулируется** (не только вкл/выкл).
- `dev::WriteCleaner::set_fan_pwm(FanPWM)` — ШИМ вентилятора (регулируемая мощность всасывания).
- `dev::CleanerData::update_wheel_switch_state()` — состояние колёс.
- Расчёт скоростей в поведениях: `ActAlignDock::CalcVelocity`, `ActFollowWall::GetVelocity`,
  навигация на Cartographer (`PoseExtrapolator`, `LocalTrajectoryBuilder2D`).

Диагностика моторов (в статусе `MsgFromRobot.StatusMsg.ErrorCode`):
`kLeftWheelWinded/kRightWheelWinded/kWheelWinded`, `kLeftWheelSuspend/kRightWheelSuspend`,
`kLeftSideBrushWinded/kRightSideBrushWinded`, `kRollingBrushWinded`, `kAbnormalFan`.

## Привязка GPIO/датчиков (из `devdriver.yml`)

Модель `x580s`, 2 боковые щётки (`UseTwoBrush:true`), гироскопа нет (`UseGyro:false`).

- Детект: бак 2-в-1 `PB12`, пылесборник `PG09`, база `PE01`, бампер-кнопка лидара `PG06`.
- Управление: бак `PB11`, UV `PG08`, лидар `PB10`, Wi-Fi LED `PE02`.
- ИК-передатчик `PB07` (PWM 38 кГц, протокол NEC), ИК-приёмники `PB03/PB04/PB06/PB05`.

## Регулируется ли скорость колёс

**Да.** `wheel_pwm_ctrl(left,right)` принимает два вещественных значения ШИМ — скорость каждого
колеса задаётся отдельно; поведения (выравнивание на док, следование вдоль стены, навигация)
вычисляют целевые скорости. Для ручного вождения есть `Ctrl_Move*` и protobuf `ManualV2{angle,velocity}`.

## Итог

- `ttyS2@115200`, владелец — `bvrobot` (dev-драйвер `dev::Controller`).
- Карта команд шасси = enum `Ctrl_*` (старт/стоп/док/движение/вентилятор/бак/…).
- Скорость колёс регулируется (PWM, два канала).
- Побайтовый формат кадра R328↔GD32 не снимался; следующий шаг при необходимости — пассивный снимок трафика `ttyS2`.
