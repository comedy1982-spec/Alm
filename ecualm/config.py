"""Project configuration: work item types, link rules, ID format, classifier dictionaries.

`ecualm init` writes these defaults to alm.json in the project folder; edit that file
to adapt types, prefixes, keywords and rules to your project. Values in alm.json
override the defaults below key by key.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

DEFAULT_CONFIG: dict = {
    "project": "ECU_PROJ",
    # ID format. Available fields: {prefix} {domain} {n}. IDs are never reused.
    # Set to "{prefix}-{n:05d}" if you prefer IDs without a domain part.
    "id_format": "{prefix}-{domain}-{n:04d}",
    "id_format_no_domain": "{prefix}-{n:04d}",
    # Work item types. aspice = process, polarion = recommended Polarion type name.
    "types": {
        "CRS":     {"prefix": "CRS",     "name": "Customer Requirement",  "aspice": "SYS.1", "polarion": "customerRequirement", "requirement": True},
        "SYS2":    {"prefix": "SYS2",    "name": "System Requirement",    "aspice": "SYS.2", "polarion": "systemRequirement",   "requirement": True},
        "SYS3":    {"prefix": "SYS3",    "name": "System Arch Element",   "aspice": "SYS.3", "polarion": "sysArchElement",      "requirement": False},
        "HSI":     {"prefix": "HSI",     "name": "HW-SW Interface",       "aspice": "SYS.3", "polarion": "hsiSpec",             "requirement": True},
        "HWE1":    {"prefix": "HWE1",    "name": "HW Requirement",        "aspice": "HWE.1", "polarion": "hardwareRequirement", "requirement": True},
        "HWE2":    {"prefix": "HWE2",    "name": "HW Arch Block",         "aspice": "HWE.2", "polarion": "hwArchBlock",         "requirement": False},
        "IF":      {"prefix": "IF",      "name": "Interface (block link)","aspice": "SYS.3/HWE.2/SWE.2", "polarion": "interface", "requirement": False},
        "HWE3_TC": {"prefix": "HWE3-TC", "name": "HW Design Verification TC", "aspice": "HWE.3", "polarion": "hwTestCase",   "requirement": False},
        "HWE4_TC": {"prefix": "HWE4-TC", "name": "HW Qualification TC",   "aspice": "HWE.4", "polarion": "hwQualTestCase",      "requirement": False},
        "SWE1":    {"prefix": "SWE1",    "name": "Software Requirement",  "aspice": "SWE.1", "polarion": "softwareRequirement", "requirement": True},
        "SWE2":    {"prefix": "SWE2",    "name": "SW Arch Element",       "aspice": "SWE.2", "polarion": "swArchElement",       "requirement": False},
        "SWE3":    {"prefix": "SWE3",    "name": "SW Unit Design",        "aspice": "SWE.3", "polarion": "swUnitDesign",        "requirement": False},
        "SWE4_TC": {"prefix": "SWE4-TC", "name": "SW Unit Test Case",     "aspice": "SWE.4", "polarion": "swUnitTestCase",      "requirement": False},
        "SWE5_TC": {"prefix": "SWE5-TC", "name": "SW Integration TC",     "aspice": "SWE.5", "polarion": "swIntTestCase",       "requirement": False},
        "SWE6_TC": {"prefix": "SWE6-TC", "name": "SW Verification TC",    "aspice": "SWE.6", "polarion": "swTestCase",          "requirement": False},
        "VAL_TC":  {"prefix": "VAL-TC",  "name": "Validation Measure",    "aspice": "VAL.1", "polarion": "validationTestCase",  "requirement": False},
        "SYS4_TC": {"prefix": "SYS4-TC", "name": "System Integration TC", "aspice": "SYS.4", "polarion": "sysIntTestCase",      "requirement": False},
        "SYS5_TC": {"prefix": "SYS5-TC", "name": "System Verification TC","aspice": "SYS.5", "polarion": "sysTestCase",         "requirement": False},
        # Document structure items (keep the document readable like a LiveDoc)
        "HDG":     {"prefix": "HDG",     "name": "Heading",               "aspice": "",      "polarion": "heading",             "requirement": False},
        "INFO":    {"prefix": "INFO",    "name": "Information",           "aspice": "",      "polarion": "information",         "requirement": False},
        "TBL":     {"prefix": "TBL",     "name": "Table",                 "aspice": "",      "polarion": "table",               "requirement": False},
        "FIG":     {"prefix": "FIG",     "name": "Figure",                "aspice": "",      "polarion": "figure",              "requirement": False},
    },
    # Allowed links: src --role--> dst  (src depends on dst; a change in dst makes the link suspect)
    "link_rules": [
        {"src": "SYS2",    "role": "derives",    "dst": ["CRS"]},
        {"src": "SYS3",    "role": "satisfies",  "dst": ["SYS2"]},
        {"src": "HSI",     "role": "satisfies",  "dst": ["SYS2"]},
        {"src": "HWE1",    "role": "refines",    "dst": ["SYS2"]},
        {"src": "HWE1",    "role": "uses",       "dst": ["HSI"]},
        {"src": "HWE2",    "role": "satisfies",  "dst": ["HWE1"]},
        {"src": "HWE2",    "role": "refines",    "dst": ["SYS3"]},
        {"src": "IF",      "role": "connects",   "dst": ["SYS3", "HWE2", "SWE2"]},
        {"src": "IF",      "role": "uses",       "dst": ["HSI"]},
        {"src": "HWE3_TC", "role": "verifies",   "dst": ["HWE2", "IF"]},
        {"src": "HWE4_TC", "role": "verifies",   "dst": ["HWE1"]},
        {"src": "SWE2",    "role": "controls",   "dst": ["HWE2"]},
        {"src": "SWE3",    "role": "controls",   "dst": ["HWE2"]},
        {"src": "SWE1",    "role": "refines",    "dst": ["SYS2"]},
        {"src": "SWE1",    "role": "uses",       "dst": ["HSI"]},
        {"src": "SWE2",    "role": "allocates",  "dst": ["SWE1"]},
        {"src": "SWE3",    "role": "refines",    "dst": ["SWE2"]},
        {"src": "SWE4_TC", "role": "verifies",   "dst": ["SWE3"]},
        {"src": "SWE5_TC", "role": "verifies",   "dst": ["SWE2"]},
        {"src": "SWE6_TC", "role": "verifies",   "dst": ["SWE1"]},
        {"src": "SYS4_TC", "role": "verifies",   "dst": ["SYS3", "HSI", "IF"]},
        {"src": "SYS5_TC", "role": "verifies",   "dst": ["SYS2"]},
        {"src": "VAL_TC",  "role": "verifies",   "dst": ["CRS"]},
        {"src": "*",       "role": "refers",     "dst": ["FIG", "TBL"]},
        {"src": "*",       "role": "relates",    "dst": ["*"]},
    ],
    # Audit coverage rules. upstream: the item must link to one of these types with this role.
    # downstream: some item of these types must link to this item with this role.
    "coverage_rules": [
        {"type": "SYS2", "direction": "upstream",   "role": "derives",   "types": ["CRS"],     "only_if_exists": True, "severity": "error", "msg": "SYS.2 가 고객 요구사항(SYS.1)에서 도출되지 않음"},
        {"type": "SWE1", "direction": "upstream",   "role": "refines",   "types": ["SYS2"],    "severity": "error", "msg": "SWE.1 이 시스템 요구사항(SYS.2)과 연결되지 않음 (고아 요구사항)"},
        {"type": "SWE1", "direction": "downstream", "role": "allocates", "types": ["SWE2"],    "only_if_exists": True, "severity": "error", "msg": "SWE.1 이 아키텍처 요소(SWE.2)에 할당되지 않음"},
        {"type": "SYS2", "direction": "downstream", "role": "verifies",  "types": ["SYS5_TC"], "only_if_exists": True, "severity": "warn",  "msg": "SYS.2 를 검증하는 시스템 시험(SYS.5) 없음"},
        {"type": "SWE1", "direction": "downstream", "role": "verifies",  "types": ["SWE6_TC"], "only_if_exists": True, "severity": "warn",  "msg": "SWE.1 을 검증하는 SW 검증 TC(SWE.6) 없음"},
        {"type": "SWE2", "direction": "downstream", "role": "verifies",  "types": ["SWE5_TC"], "only_if_exists": True, "severity": "warn",  "msg": "SWE.2 를 검증하는 통합 TC(SWE.5) 없음"},
        {"type": "HSI",  "direction": "downstream", "role": "verifies",  "types": ["SYS4_TC"], "only_if_exists": True, "severity": "warn",  "msg": "HSI 항목을 검증하는 시스템 통합 TC(SYS.4) 없음"},
        {"type": "HWE1", "direction": "upstream",   "role": "refines",   "types": ["SYS2"],    "severity": "error", "msg": "HWE.1 이 시스템 요구사항(SYS.2)과 연결되지 않음 (고아 요구사항)"},
        {"type": "HWE1", "direction": "downstream", "role": "satisfies", "types": ["HWE2"],    "only_if_exists": True, "severity": "error", "msg": "HWE.1 이 HW 블록(HWE.2)에 할당되지 않음"},
        {"type": "HWE1", "direction": "downstream", "role": "verifies",  "types": ["HWE4_TC"], "only_if_exists": True, "severity": "warn",  "msg": "HWE.1 을 검증하는 HW 적격성 TC(HWE.4) 없음"},
        {"type": "HWE2", "direction": "downstream", "role": "verifies",  "types": ["HWE3_TC"], "only_if_exists": True, "severity": "warn",  "msg": "HW 블록(HWE.2)을 검증하는 HW 설계 검증 TC(HWE.3) 없음"},
    ],
    # ASPICE stages shown in the UI (left-to-right on the V). `next` = stages this one can be deployed to.
    "stages": [
        {"id": "SYS1", "aspice": "SYS.1", "name": "고객 요구사항",       "short": "CRS",  "types": ["CRS"],           "next": ["SYS2"],                 "side": "spec"},
        {"id": "SYS2", "aspice": "SYS.2", "name": "시스템 요구사항",     "short": "SRS",  "types": ["SYS2"],          "next": ["SYS3", "HWE1", "SWE1", "SYS5"], "side": "spec"},
        {"id": "SYS3", "aspice": "SYS.3", "name": "시스템 아키텍처·HSI", "short": "SAD",  "types": ["SYS3", "HSI"],   "next": ["HWE2", "SWE1", "SYS4"], "side": "spec", "canvas": "SYS3"},
        {"id": "HWE1", "aspice": "HWE.1", "name": "HW 요구사항",         "short": "HWRS", "types": ["HWE1"],          "next": ["HWE2", "HWE4"],         "side": "spec"},
        {"id": "HWE2", "aspice": "HWE.2", "name": "HW 설계 (블록도)",    "short": "HWAD", "types": ["HWE2"],          "next": ["HWE3"],                 "side": "spec", "canvas": "HWE2"},
        {"id": "SWE1", "aspice": "SWE.1", "name": "SW 요구사항",         "short": "SWRS", "types": ["SWE1"],          "next": ["SWE2", "SWE6"],         "side": "spec"},
        {"id": "SWE2", "aspice": "SWE.2", "name": "SW 아키텍처",         "short": "SWAD", "types": ["SWE2"],          "next": ["SWE3", "SWE5"],         "side": "spec", "canvas": "SWE2"},
        {"id": "SWE3", "aspice": "SWE.3", "name": "SW 상세설계",         "short": "SWDD", "types": ["SWE3"],          "next": ["SWE4"],                 "side": "spec"},
        {"id": "SWE4", "aspice": "SWE.4", "name": "SW 유닛 검증",        "short": "UT",   "types": ["SWE4_TC"],       "next": [],                       "side": "verify", "verifies": "SWE3"},
        {"id": "SWE5", "aspice": "SWE.5", "name": "SW 컴포넌트·통합 검증","short": "IT",   "types": ["SWE5_TC"],       "next": [],                       "side": "verify", "verifies": "SWE2"},
        {"id": "SWE6", "aspice": "SWE.6", "name": "SW 검증",             "short": "SWT",  "types": ["SWE6_TC"],       "next": [],                       "side": "verify", "verifies": "SWE1"},
        {"id": "HWE3", "aspice": "HWE.3", "name": "HW 설계 대비 검증",   "short": "HWDV", "types": ["HWE3_TC"],       "next": [],                       "side": "verify", "verifies": "HWE2"},
        {"id": "HWE4", "aspice": "HWE.4", "name": "HW 요구사항 대비 검증","short": "HWQT", "types": ["HWE4_TC"],       "next": [],                       "side": "verify", "verifies": "HWE1"},
        {"id": "SYS4", "aspice": "SYS.4", "name": "시스템 통합·통합 검증","short": "SIT",  "types": ["SYS4_TC"],       "next": [],                       "side": "verify", "verifies": "SYS3"},
        {"id": "SYS5", "aspice": "SYS.5", "name": "시스템 검증",         "short": "SYT",  "types": ["SYS5_TC"],       "next": [],                       "side": "verify", "verifies": "SYS2"},
        # VAL.1: is the integrated product fit for its intended use, judged against the stakeholder requirements
        {"id": "VAL1", "aspice": "VAL.1", "name": "밸리데이션",          "short": "VAL",  "types": ["VAL_TC"],        "next": [],                       "side": "verify", "verifies": "SYS1"},
    ],
    # Section names used when a stage document is laid out by domain (PAM 4.0 structure)
    "domain_names": {"PWR": "전원·운용 모드", "MOT": "모터 제어·캘리브레이션", "COM": "통신", "DIAG": "진단", "SAFE": "기능 안전·고장 검출",
                      "ENV": "환경·EMC", "MECH": "기구", "ARCH": "SW 아키텍처 제약", "TIME": "타이밍·성능", "NVM": "비휘발성 메모리",
                      "SEC": "보안", "MFG": "제조·EOL", "HSI": "HW-SW 인터페이스", "GEN": "일반"},
    # When a native ID carries a domain segment (REQ-CTRL-012), map it to our domain codes
    "native_domain_map": {"PWR": "PWR", "ENV": "ENV", "MECH": "MECH", "MOT": "MOT", "SAFE": "SAFE", "ARCH": "ARCH", "CTRL": "MOT", "CAL": "MOT",
                          "MODE": "PWR", "COM": "COM", "CAN": "COM", "DIAG": "DIAG", "UDS": "DIAG", "FDET": "SAFE", "NVM": "NVM", "UPD": "SEC",
                          "SEC": "SEC", "TIME": "TIME", "STAT": "DIAG", "EOL": "MFG", "MFG": "MFG", "ELEC": "PWR", "HSI": "HSI", "HW": "MECH", "SW": "GEN",
                          "ASSIST": "MOT", "ADAS": "MOT", "SENS": "MOT", "PERF": "MOT", "THERM": "PWR",
                          "LOCK": "MOT", "YAW": "MOT", "CLU": "MOT", "AR": "ARCH", "AUTOSAR": "ARCH"},
    # Section titles that decide the level in an integrated SRS (strong hint)
    "level_section_hints": {"SYS2": ["시스템 요구사항", "system requirement", "하드웨어 요구사항", "기구", "환경"],
                            "SWE1": ["소프트웨어 요구사항", "software requirement", "SW 요구사항"]},
    # SYS.3 system elements a SYS.2 requirement of a domain is allocated to (derive SYS2 → SYS3)
    # Product-neutral names; set your own element names per project in alm.json ("sys3_allocation").
    "sys3_allocation": {
        "PWR":  ["전원 회로 (PMIC)", "제어기 MCU"],
        "MOT":  ["액추에이터 및 센서", "구동 드라이버", "제어기 MCU"],
        "COM":  ["통신 트랜시버", "제어기 MCU"],
        "DIAG": ["제어기 MCU"],
        "SAFE": ["제어기 MCU", "하드웨어 안전 차단 경로 (Shut-off Path)"],
        "ENV":  ["PCB 및 하우징"],
        "MECH": ["기구부 및 커넥터"],
        "GEN":  ["제어기 MCU"],
    },
    # Default block diagram of those elements: where each is placed (column, row) and the interfaces drawn between
    # them when both ends exist (derive SYS2 → SYS3). Drafts to review; set your own in alm.json ("sys3_diagram").
    # Layer and default responsibility of each system element. ext = outside the ECU boundary, hw / sw = inside.
    "sys3_elements": {
        "제어기 MCU": {"layer": "hw", "role": "모든 SW 요소의 실행 플랫폼. 코어·메모리와 PWM·ADC·통신 페리페럴을 제공한다."},
        "전원 회로 (PMIC)": {"layer": "hw", "role": "배터리 전압을 내부 전원 레일로 변환하고 리셋·와치독으로 MCU 를 감시한다."},
        "통신 트랜시버": {"layer": "hw", "role": "차량 버스의 물리 계층 변환과 웨이크업 감지를 수행한다."},
        "구동 드라이버": {"layer": "hw", "role": "구동 지령을 증폭해 액추에이터를 구동하고 구동 전류를 측정한다."},
        "하드웨어 안전 차단 경로 (Shut-off Path)": {"layer": "hw", "role": "SW 와 독립된 경로로 구동을 차단해 안전 상태를 만든다."},
        "PCB 및 하우징": {"layer": "hw", "role": "회로 기판과 하우징. 환경·EMC 조건을 견딘다."},
        "기구부 및 커넥터": {"layer": "hw", "role": "외부 커넥터와 기구부."},
        "액추에이터 및 센서": {"layer": "ext", "role": "제어 대상 액추에이터와 그 센서 (ECU 경계 밖)."},
        "차량 전원 (배터리·IGN)": {"layer": "ext", "role": "ECU 에 전원과 점화 신호를 공급하는 차량 측 전원."},
        "차량 네트워크 (CAN)": {"layer": "ext", "role": "ECU 와 신호를 주고받는 차량 측 제어기와 버스."},
    },
    # System-level SW elements. A SYS.2 requirement goes to the SW element whose keywords it mentions most
    # (else the one that lists its domain), and to the HW elements whose keywords it mentions.
    "sys3_sw_elements": [
        {"name": "통신·진단 SW", "domains": ["COM", "DIAG", "MFG"], "role": "차량 통신 송수신과 무결성 검증, 진단 서비스와 고장 코드 관리.",
         "keywords": ["CAN", "E2E", "타임아웃", "UDS", "DTC", "진단", "NM", "PDU", "DID", "스냅숏", "EOL", "신호"]},
        {"name": "토크·위치 제어 SW", "domains": ["MOT", "GEN"], "role": "요구 토크를 액추에이터 위치·전류 지령으로 바꾸고 제어 루프를 수행.",
         "keywords": ["토크", "위치 제어", "전류 제어", "PID", "FOC", "이득", "Kiss", "학습", "캘리브레이션", "견인", "요 ", "휠속", "프리로드"]},
        {"name": "열 모델·보호 SW", "domains": [], "role": "온도를 추정하고 과열 시 허용 출력을 제한.",
         "keywords": ["온도", "열 모델", "과열", "마모", "슬립 에너지", "열 보호", "디레이팅"]},
        {"name": "기능 안전 감시 SW", "domains": ["SAFE"], "role": "지령과 실측을 교차 검증하고 안전 목표 위반 시 안전 상태로 천이시킨다.",
         "keywords": ["안전", "SAFE", "FTTI", "타당성", "감시", "고장 반응", "의도하지 않은", "이중 측정", "불일치"]},
        {"name": "모드·전원 관리 SW", "domains": ["PWR", "NVM", "TIME"], "role": "운용 상태 천이, 기동·셧다운, 전압 범위별 동작과 비휘발성 데이터 관리.",
         "keywords": ["상태", "천이", "SLEEP", "INIT", "STANDBY", "웨이크", "셧다운", "NvM", "KL15", "KL30", "전압", "암전류", "크랭킹"]},
        {"name": "보안·업데이트 SW", "domains": ["SEC"], "role": "보안 통신, 키 관리, 부트와 SW 업데이트.",
         "keywords": ["보안", "SecOC", "HSM", "부트", "OTA", "업데이트", "서명", "키 "]},
        {"name": "BSW / MCAL", "domains": ["ARCH"], "role": "MCU 하드웨어 추상화와 기본 서비스 (드라이버, OS, 와치독 관리).",
         "keywords": ["AUTOSAR", "MCAL", "BswM", "EcuM", "OS ", "태스크", "CDD", "ARXML", "RTE", "WdgM", "스택 사용", "CPU 부하"]},
    ],
    "sys3_hw_keywords": {
        "전원 회로 (PMIC)": ["KL30", "KL15", "전압", "암전류", "크랭킹", "리셋", "센서 전원"],
        "통신 트랜시버": ["트랜시버", "Partial Networking", "웨이크업"],
        "구동 드라이버": ["게이트", "상전류", "인버터", "PWM", "과전류", "션트", "MOSFET"],
        "하드웨어 안전 차단 경로 (Shut-off Path)": ["차단", "비교기", "독립된 하드웨어", "와치독 위반"],
        "제어기 MCU": ["Lockstep", "RAM", "ROM", "Flash", "코어", "HSM", "MPU"],
        "PCB 및 하우징": ["방수", "진동", "EMC", "하우징", "염수", "CISPR", "ISO 16750"],
        "기구부 및 커넥터": ["커넥터", "하네스"],
    },
    # Default block diagram: where each element is placed (column, row; rows follow the layers) and the interfaces
    # drawn when both ends exist (derive SYS2 → SYS3). Drafts to review; set your own in alm.json ("sys3_diagram").
    "sys3_diagram": {
        "layout": {"차량 네트워크 (CAN)": [0, 0], "차량 전원 (배터리·IGN)": [1, 0], "액추에이터 및 센서": [3, 0],
                   "통신 트랜시버": [0, 1], "전원 회로 (PMIC)": [1, 1], "제어기 MCU": [2, 1], "구동 드라이버": [3, 1],
                   "기구부 및 커넥터": [0, 2], "PCB 및 하우징": [1, 2], "하드웨어 안전 차단 경로 (Shut-off Path)": [3, 2],
                   "모드·전원 관리 SW": [0, 3], "보안·업데이트 SW": [1, 3], "BSW / MCAL": [2, 3], "기능 안전 감시 SW": [3, 3],
                   "통신·진단 SW": [0, 4], "토크·위치 제어 SW": [1, 4], "열 모델·보호 SW": [2, 4]},
        "interfaces": [
            ["전원 회로 (PMIC)", "제어기 MCU", "power", "MCU 전원", ["5V", "3.3V", "리셋"]],
            ["전원 회로 (PMIC)", "구동 드라이버", "power", "드라이버 전원", ["배터리 전압"]],
            ["하드웨어 안전 차단 경로 (Shut-off Path)", "구동 드라이버", "digital", "게이트 차단", ["게이트 차단"]],
            ["통신 트랜시버", "BSW / MCAL", "can", "CAN RX/TX", ["CAN RX", "CAN TX", "트랜시버 모드 제어"]],
            ["BSW / MCAL", "구동 드라이버", "pwm", "PWM·게이트 인에이블", ["PWM", "게이트 인에이블"]],
            ["구동 드라이버", "BSW / MCAL", "analog", "전류 측정", ["상전류 ADC"]],
            ["BSW / MCAL", "전원 회로 (PMIC)", "spi", "와치독 서비스", ["와치독 트리거"]],
            ["BSW / MCAL", "하드웨어 안전 차단 경로 (Shut-off Path)", "digital", "차단 요청", ["차단 요청"]],
            ["통신·진단 SW", "토크·위치 제어 SW", "sw", "검증된 목표값", ["목표 토크", "차량 상태 신호"]],
            ["열 모델·보호 SW", "토크·위치 제어 SW", "sw", "출력 제한값", ["최대 허용 토크"]],
            ["토크·위치 제어 SW", "기능 안전 감시 SW", "sw", "지령·실측 교차 검증", ["지령 토크", "추정 토크"]],
            ["토크·위치 제어 SW", "BSW / MCAL", "sw", "구동 듀티 요청", ["PWM 듀티"]],
            ["기능 안전 감시 SW", "BSW / MCAL", "sw", "안전 상태 트리거", ["게이트 차단 요청"]],
            ["모드·전원 관리 SW", "토크·위치 제어 SW", "sw", "운용 상태", ["운용 상태", "토크 제한 사유"]],
            ["통신·진단 SW", "BSW / MCAL", "sw", "통신 스택", ["PDU 송수신"]],
            # used only where the project has no SW elements (older element sets)
            ["통신 트랜시버", "제어기 MCU", "can", "차량 통신", ["CAN-FD Rx/Tx"], "no_sw"],
            ["제어기 MCU", "구동 드라이버", "pwm", "구동 지령", ["PWM", "게이트 인에이블"], "no_sw"],
            ["구동 드라이버", "액추에이터 및 센서", "mech", "모터 상 출력", ["U", "V", "W"], "no_sw"],
            ["액추에이터 및 센서", "제어기 MCU", "analog", "위치·전류·온도 피드백", ["위치", "상전류", "온도"], "no_sw"],
            ["제어기 MCU", "하드웨어 안전 차단 경로 (Shut-off Path)", "digital", "차단 지령·와치독", ["차단 요청", "와치독"], "no_sw"],
        ],
        # A first sequence over those elements: the control loop and the reaction to a safety violation. A skeleton
        # without figures — created once, when every element it names exists and no sequence has been written yet.
        "scenario": {"title": "제어 루프와 고장 반응 (초안)", "lines": [
            "차량 네트워크 (CAN) -> 통신·진단 SW: 목표값 수신",
            "통신·진단 SW -> 토크·위치 제어 SW: 검증된 목표값",
            "loop 제어 주기",
            "BSW / MCAL -> 토크·위치 제어 SW: 위치·전류 측정값",
            "토크·위치 제어 SW -> 기능 안전 감시 SW: 지령·실측 값",
            "alt 정상",
            "토크·위치 제어 SW -> BSW / MCAL: 구동 듀티 요청",
            "BSW / MCAL -> 구동 드라이버: PWM 출력",
            "else 안전 목표 위반 검출",
            "기능 안전 감시 SW -> BSW / MCAL: 안전 상태 트리거",
            "BSW / MCAL -> 하드웨어 안전 차단 경로 (Shut-off Path): 차단 요청",
            "하드웨어 안전 차단 경로 (Shut-off Path) -> 구동 드라이버: 게이트 차단",
            "end",
            "end"]},
    },
    # Releases a requirement can be assigned to (SYS.2 / SWE.1 / HWE.1: prioritise per release)
    "releases": ["A-Sample", "B-Sample", "C-Sample", "SOP"],
    # What must hold before an item may be set to "approved" (CL2: review and approval criteria).
    # A manager can still approve with a recorded reason. Remove a rule, or set enabled=false, to relax.
    "approval_gate": {"enabled": True, "rules": ["audit_error", "required", "suspect", "links_reviewed", "open_findings"]},
    # SWE.4: which verification measures every unit needs, and the coverage it has to reach (%)
    "unit_verification": {"required": ["static", "review", "test"], "coverage": {"statement": 100, "branch": 80}},
    # SYS.2 domains whose requirements are refined into HW requirements (derive SYS2 → HWE1).
    # A requirement also qualifies when it contains one of hwe1_keywords. MECH/MFG stay at SYS.2.
    "hwe1_domains": ["PWR", "SAFE", "ENV", "HSI"],
    "hwe1_keywords": ["전압", "전류", "회로", "PCB", "하드웨어", "비교기", "MOSFET", "게이트", "PMIC", "와치독", "ESD", "EMC",
                      "트랜시버", "센서 전원", "단락", "접합 온도", "핀", "커넥터 핀", "Shut-off"],
    # Signal classes of interfaces drawn on the block diagram (colour = categorical slot order)
    "signal_classes": {"power": "전원", "pwm": "PWM·게이트", "spi": "SPI·디지털 버스", "can": "CAN / CAN-FD",
                       "analog": "아날로그 피드백", "digital": "디지털 I/O·고장 신호", "mech": "기계·전력 출력",
                       "sw": "SW 데이터 (RTE)"},
    # SWE.2 AUTOSAR components a SWE.1 requirement of a domain is allocated to (derive SWE1 → SWE2)
    "swe2_allocation": {
        "MOT":  [{"name": "SWC_PosCtrl", "layer": "ASW"}, {"name": "CDD_BldcDrv", "layer": "CDD", "if": ["PWM", "전류", "ADC", "GTM", "EVADC", "1ms", "100us"]}],
        "COM":  [{"name": "SWC_ComHandler", "layer": "ASW"}, {"name": "BSW_Com", "layer": "BSW"}],
        "DIAG": [{"name": "SWC_DiagMgr", "layer": "ASW"}, {"name": "BSW_Dcm_Dem", "layer": "BSW"}],
        "SAFE": [{"name": "SWC_SafetyMonitor", "layer": "ASW"}],
        "PWR":  [{"name": "SWC_PowerMgr", "layer": "ASW"}, {"name": "BSW_EcuM", "layer": "BSW"}],
        "GEN":  [{"name": "SWC_AppMain", "layer": "ASW"}],
    },
    # Requirement sentence detection (regex, case-insensitive)
    "requirement_patterns": [
        r"야\s*(한다|함|합니다|하며|하고|하는)",
        r"(할|될)\s*것\b",
        r"(가진다|갖는다|제공한다|지원한다|수행한다|출력한다|전송한다|송신한다|판단한다|검출한다|저장한다|설정한다|진입한다|제어한다|유지한다|차단한다|천이한다|금지한다|허용한다)\s*[.。]?\s*$",
        r"\b(shall|must)\b",
        r"\b(should|will)\b\s+\w+",
    ],
    # Sentences matching these are always information, never requirements
    "info_patterns": [r"^\s*(본|이)\s*(문서|규격|사양서)", r"^\s*(this|the present)\s+document", r"^\s*(적용\s*규격|참고\s*문서|약어|용어)\s*[:：]",
                      r"^\s*(예|예시|참고|note|e\.g\.)\s*[:：)]", r"^\s*['\"‘“]", r"^\s*(ASIL\s+\S+\s*·\s*)?(검증|근거|비고|출처)\s*[:：]",
                      r"^\s*(표|그림|Table|Figure)\s*\d+"],
    # Sentences starting like this depend on the previous one -> flagged after atomic split
    "anaphora_words": ["이때", "이 때", "이 경우", "그 결과", "그 후", "단,", "또한", "In this case", "Then"],
    # Native requirement IDs that may already exist in customer/legacy documents
    "native_id_pattern": r"\b([A-Z][A-Z0-9]{1,10}(?:[-_][A-Z0-9]{1,10}){0,3}[-_]\d{1,6})\b",
    # SYS.2 vs SWE.1 keyword scoring (integrated SRS split)
    "level_keywords": {
        "SYS2": ["전압", "작동 전압", "동작 전압", "암전류", "소비 전류", "EMC", "ESD", "내성", "온도 범위", "작동 온도", "보관 온도",
                  "진동", "충격", "방수", "IP6", "하우징", "커넥터", "기구", "중량", "치수", "스트로크", "토크", "소음", "내구",
                  "수명", "사이클", "환경", "부하", "차량", "시스템은", "제어기는", "액추에이터는", "ECU는", "PCB", "하드웨어"],
        "SWE1": ["소프트웨어", "SW는", "주기", "태스크", "Task", "ms", "μs", "us 주기", "알고리즘", "PID", "필터", "디바운스",
                  "debounce", "CAN 신호", "메시지", "Timeout", "타임아웃", "Alive", "CRC", "DTC", "UDS", "DID", "0x", "세션",
                  "NvM", "EEPROM", "저장", "상태 머신", "상태로 천이", "천이", "플래그", "카운터", "PWM 듀티", "듀티", "ADC",
                  "샘플링", "계산", "보정", "학습", "Homing", "영점", "프로파일", "RTE", "SWC", "CDD", "BSW"],
    },
    # Domain tags used inside IDs and for filtering
    "domain_keywords": {
        "PWR":  ["전압", "전원", "저전압", "과전압", "암전류", "소비 전류", "배터리", "IG", "슬립", "Sleep", "웨이크업", "Wake", "voltage", "power"],
        "MOT":  ["모터", "BLDC", "토크", "속도", "위치", "스트로크", "PWM", "PID", "프로파일", "영점", "Homing", "회전", "motor", "position"],
        "COM":  ["CAN", "메시지", "신호", "Timeout", "타임아웃", "Alive", "CRC", "DBC", "LIN", "통신", "message", "signal"],
        "DIAG": ["DTC", "UDS", "진단", "DID", "0x10", "0x19", "0x22", "0x2E", "0x31", "세션", "NRC", "diagnos"],
        "SAFE": ["Fail-safe", "페일세이프", "fail safe", "과전류", "과온", "구속", "Stall", "고장", "이상", "차단", "ASIL", "safe state", "안전"],
        "ENV":  ["온도 범위", "작동 온도", "EMC", "ESD", "진동", "충격", "방수", "습도", "environment"],
        "MECH": ["기구", "하우징", "커넥터", "중량", "치수", "장착", "mechanical"],
        "NVM":  ["NvM", "비휘발성", "플래시", "EEPROM", "캘리브레이션 블록"],
        "SEC":  ["보안", "SecurityAccess", "Seed", "서명", "ECDSA", "SecOC", "디버그 인터페이스"],
        "TIME": ["WCET", "데드라인", "엔드-투-엔드", "지연이", "실행 시간"],
        "ARCH": ["AUTOSAR", "BSW", "RTE", "OS 태스크", "CPU 부하", "MISRA", "스택"],
        "MFG":  ["EOL", "제조", "일련번호", "IPC-A", "코팅", "ppm", "양산"],
        "HSI":  ["핀", "Pin", "포트", "Port", "GTM", "EVADC", "QSPI", "MCMCAN", "채널", "Channel"],
        "GEN":  [],
    },
    # Ambiguous wording (PAM 4.0 verifiability)
    "ambiguous_words": ["빠르게", "신속", "신속히", "즉시", "안정적", "안정적으로", "적절", "적절히", "적절한", "충분", "충분히", "가능한 한",
                         "최소화", "최대화", "최적", "원활", "효율적", "약 ", "대략", "정도", "등의", "등을", "기타", "필요 시", "필요시",
                         "quickly", "fast", "appropriate", "sufficient", "as soon as possible", "user-friendly",
                         "robust", "approximately", "etc", "and/or", "if possible", "minimize", "maximize"],
    # Words that indicate a time/quantity requirement which then needs a number + unit
    "quantity_triggers": ["시간", "주기", "응답", "지연", "이내", "timeout", "타임아웃", "디바운스", "전압", "전류", "온도", "속도", "토크"],
    # Header words that mark a table as a requirement table (each row becomes an item)
    "req_table_headers": ["요구사항", "요구 사항", "requirement", "description", "설명", "내용", "사양", "specification"],
    "id_table_headers": ["id", "no", "no.", "번호", "req id", "요구사항 id", "식별자"],
    # Header words that mark a table as a pin map (each row becomes an HSI item)
    "pin_table_headers": ["pin", "핀", "port", "포트", "net", "넷", "peripheral", "주변장치"],
    # Similarity thresholds for stable ID matching on re-import
    "match_threshold": 0.62,
    # Optional AI refinement. provider: "none" | "anthropic" | "openai_compatible" (on-prem LLM)
    "llm": {"provider": "none", "model": "claude-sonnet-5-5", "base_url": "", "api_key_env": "ANTHROPIC_API_KEY"},
    # Login for the web UI. Turn off only for a single-user PC: "auth": {"enabled": false}
    "auth": {"enabled": True, "session_hours": 12, "idle_minutes": 120},
}


# list-valued keys: entries a newer version adds are appended to an older alm.json (by key) unless
# the project sets "strict_lists": true. The project's own entries always win.
_LIST_KEYS = {"stages": lambda e: e["id"], "link_rules": lambda e: (e["src"], e["role"]),
              "coverage_rules": lambda e: (e["type"], e["direction"], e["role"], tuple(e["types"]))}


_OLD_NAMES = {"SWE4": "유닛 검증", "SWE5": "SW 통합 검증", "HWE3": "HW 설계 검증", "HWE4": "HW 적격성 시험", "SYS4": "시스템 통합 검증"}


def load_config(root: Path) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["_root"] = str(root)
    path = root / "alm.json"
    if path.exists():
        user = json.loads(path.read_text(encoding="utf-8"))
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            elif k in _LIST_KEYS and isinstance(v, list) and not user.get("strict_lists"):
                key = _LIST_KEYS[k]
                have = {key(e) for e in v}
                merged = list(v)
                for i, e in enumerate(DEFAULT_CONFIG[k]):
                    if key(e) not in have:
                        merged.insert(min(i, len(merged)), copy.deepcopy(e))
                if k == "stages":   # new stages must also be reachable from the project's own stages
                    for s in merged:
                        d = next((x for x in DEFAULT_CONFIG["stages"] if x["id"] == s["id"]), None)
                        if d:
                            s["next"] = list(dict.fromkeys(s.get("next", []) + [n for n in d["next"] if n not in s.get("next", [])]))
                            if d.get("canvas") and "canvas" not in s:
                                s["canvas"] = d["canvas"]
                cfg[k] = merged
            else:
                cfg[k] = v
    for st in cfg["stages"]:          # stage names of earlier versions -> PAM 4.0 wording (a name the project chose is kept)
        if _OLD_NAMES.get(st["id"]) == st.get("name"):
            st["name"] = next(d["name"] for d in DEFAULT_CONFIG["stages"] if d["id"] == st["id"])
    return cfg


def write_default_config(root: Path) -> Path:
    path = root / "alm.json"
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
