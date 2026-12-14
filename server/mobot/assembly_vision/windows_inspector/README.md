# 조립 직후 부품 검사 테스트

조립 위치의 웹캠에서 머리와 양팔을 검출하고, 직접 선택한 주문 부품과 대조하는 C# 독립 테스트 도구입니다. 화면과 JSON에 정상, 누락, 오장착 또는 판정 보류를 표시합니다. [Alpha의 공정·통신 기준](../../../../docs/HARDWARE_WORKFLOW.md)에서 정의한 부품 코드와 판정명을 사용합니다.

## 빌드 및 실행

Windows 10 22H2 또는 Windows 11 x64, .NET SDK 10, .NET Framework 4.8 개발자 팩 및 Windows SDK 10.0.26100.0에서 빌드합니다. 다른 Windows SDK를 사용할 때는 `-p:WindowsWinMd=경로`로 해당 SDK의 `UnionMetadata/<버전>/Windows.winmd`를 지정하세요.

1. 기존 8개 클래스, 640×640 입력을 사용하는 ONNX 모델을 이 폴더의 `model/best.onnx`에 놓습니다. 클래스 순서는 `model/classes.txt`와 같아야 합니다. 모델 파일은 로컬에서 배치합니다.
2. 이 폴더에서 `dotnet build RobotCamera.csproj -c Release`를 실행하고, `bin/Release/net48/win-x64/RobotCamera.exe`를 엽니다. 실행 PC에 .NET Framework 4.8 및 ONNX Runtime에 필요한 x64 Visual C++ 재배포 가능 패키지가 설치돼 있어야 합니다.
3. 웹캠 영상에서 **검사 영역 지정**을 눌러 머리·로봇 기준 왼팔·오른팔 영역을 순서대로 드래그합니다. 카메라를 옮기거나 회전하면 영역을 다시 지정합니다.
4. 주문 부품을 선택합니다. 몸통의 위치와 해당 자리의 가림 여부를 확인해 체크하고 **검사**를 누릅니다. 결과는 **결과 JSON 복사**로 확인할 수 있습니다.

부품 후보가 없는 서로 다른 프레임 3장과 정위치·가림 없음 확인을 바탕으로 누락을 판정합니다. 확인이 필요한 경우 촬영 화면과 함께 해당 부위를 표시합니다. 약한 후보나 검출 불일치는 부위별로 보류 사유를 보여줍니다.

주문 부품 선택을 변경하면 화면의 판정과 JSON 복사 버튼이 초기화됩니다. 촬영 시간이 초과되면 프레임이 없는 경우 `NO_FRAME`, 서로 다른 프레임이 부족한 경우 `INSUFFICIENT_FRAMES`라는 보류 사유를 기록하고 JSON을 복사할 수 있습니다. `INSUFFICIENT_FRAMES`는 독립 시험 도구에서 쓰는 사유입니다.

사진으로 누락을 확인할 때는 몸통의 위치와 가림 여부를 확인한 뒤 `RobotCamera.exe --inspect-images regions.json H1 L1 R2 image1.jpg image2.jpg image3.jpg --confirm-visible`을 실행합니다. 확인 옵션을 생략하면 검출되지 않은 부위는 판정 보류입니다.

## 서버 연결용 명령

서버는 카메라를 직접 열지 않는 아래 명령을 사용합니다. 모든 좌표는 회전 전 원본 프레임 기준 정규화 값 `[left, top, right, bottom]`입니다. `--rotate 90`은 모델 입력만 시계 방향으로 돌리고, 검출 박스는 원본 좌표로 되돌립니다. 이전 시험용 `--rotate-90`도 같은 뜻으로 받습니다.

- `RobotCamera.exe --inspect-images regions.json H2 L3 R1 frame1.png frame2.png frame3.png --empty empty.png --rotate 90`: 서버가 IR1 정차 중 같은 회차에서 모은 서로 다른 CAM1 프레임 3장과 몸통만 둔 빈 슬롯 기준 사진으로 검사합니다. 판정 JSON에 `frame_size`, `rotation`, `distinct_frames`, `empty_limits`, 원본 기준 `detections`, 부위별 `empty_evidence`(`usable`, `matched`, `max_changed_cells`, `max_colored`, 참고용 `max_distance`)를 함께 출력합니다.
  - 누락(`MISSING`)은 서로 다른 프레임 3장 모두에서 다음을 만족할 때만 나옵니다: 해당 영역에 검출 후보가 없음, 부품 색(HSV 채도 >90·명도 >60) 픽셀이 1% 미만, 영역을 32×32 칸으로 나눴을 때 빈 슬롯 사진과 평균 BGR 차이 30을 넘는 칸이 15% 이하.
  - 부품은 모두 유색(연두·노랑·파랑·주황·빨강)이고 몸통·배경·팔레트는 무채색이라 색 기준이 밝기·정차 위치 변화에 강합니다. 칸 비율 기준은 흰 그리퍼 같은 무채색 가림을 걸러 내면서 몸통 윗변이 몇 px 어긋나거나 기울어진 정도(현장 측정 7~8%)는 허용합니다. 2026-12-09 현장 측정: 빈 자리 0~8%·색 0.2% 이하, 부품 있음 29~58%·색 24~39%.
  - 빈 슬롯 사진의 같은 영역에 검출이나 부품 색이 있으면 그 부위는 `EmptyReferenceUnusable`, 색이 있거나 많이 다르면(가림·다른 물체·큰 위치 변화) `NotEmptyLike`로 판정 보류(`UNKNOWN`)입니다. 프레임이 3장보다 적거나 같은 프레임이 반복되면 `InsufficientFrames`로 보류합니다.
  - `--empty`와 `--confirm-visible`은 함께 쓸 수 없습니다. 빈 슬롯 사진은 검사 프레임과 같은 해상도·방향(회전 전 원본)이어야 합니다.
- `RobotCamera.exe --image-json frame.png --rotate 90`: 전체 영상 검출 결과(`part_id`, `score`, `box`)를 출력합니다.
- `RobotCamera.exe --edit-regions frame.png yolo-regions.json --rotate 90`: 저장한 CAM1 프레임을 돌려 보여주고 머리·왼팔·오른팔 영역을 지정해 서버용 검사 영역 파일로 저장합니다.

## 검증

`dotnet run --project tests/InspectionSmoke.csproj -c Release`는 모의 검출을 사용해 일치, 오장착, 누락, 확인 대기, 중복 프레임, 낮은 점수와 검출 불일치, 빈 슬롯 기준 일치·불일치·사용 불가와 패치 계산을 점검합니다.

실제 검사 위치의 웹캠에서는 완성품과 한 부품을 뺀 제품을 각각 배치해 정상과 누락을 확인하고, 기대 코드가 다른 주문으로 오장착을 확인합니다. 이 도구의 주문 입력과 JSON은 독립 시험용입니다. 촬영 시작 조건, 실제 주문·QR·검사 ID 매칭과 AGV 배송 연결은 [통합 이슈 #25](https://github.com/Esp3ra/2026-Moble-3rd-Team-Project/issues/25)에서 협의합니다.
