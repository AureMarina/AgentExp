#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import sys
import argparse
import re
from typing import Any, Dict, List, Union

# 同时支持未转义和带反斜杠转义的两种 docid 形式
DOCID_REGEX_NORMAL  = re.compile(r'"docid"\s*:\s*"([^"]+)"')
DOCID_REGEX_ESCAPED = re.compile(r'\\"docid\\"\s*:\s*\\"([^"\\]+)\\"')

def load_nested_json(val: Union[str, Any], max_depth: int = 5) -> Any:
    """
    尝试最多 max_depth 次 json.loads：
    - 如果还是 str 就继续解；
    - 解成 list/dict/其他非 str 就停；
    - 任一层失败则退出循环，返回当前 val。
    """
    cur = val
    for _ in range(max_depth):
        if not isinstance(cur, str):
            break
        s = cur.strip()
        try:
            nxt = json.loads(s)
            cur = nxt
            if not isinstance(cur, str):
                break
        except Exception:
            break
    return cur

def try_unescape_string(s: str) -> str:
    """
    把依然是字符串的内容做一次“解转义”：
    - 如果本身是 JSON 字符串（两端带引号），直接 json.loads(s)
    - 否则尝试包装成 JSON 字符串再 loads
    失败则原样返回
    """
    t = s.strip()
    try:
        return json.loads(t)
    except Exception:
        try:
            return json.loads(f'"{t}"')
        except Exception:
            return s

def parse_json_maybe(s: Union[str, dict, list]) -> Any:
    """
    尽可能把字符串解析成 JSON；若已是结构体则原样返回；失败返回原始值。
    """
    if isinstance(s, (dict, list)) or s is None:
        return s
    if not isinstance(s, str):
        return s
    txt = s.strip()
    try:
        return json.loads(txt)
    except Exception:
        # 再尝试一次“解一次再解一次”
        try:
            inner = json.loads(txt)
            if isinstance(inner, str):
                try:
                    return json.loads(inner)
                except Exception:
                    return inner
            return inner
        except Exception:
            return s  # 留给正则兜底

def extract_docids(output_field: Any) -> List[str]:
    """
    从 output 字段尽量抽取 docid 列表。兼容 list/dict/字符串（含多重转义 JSON）。
    """
    # 第1步：尽力把字符串解成结构体
    data = load_nested_json(output_field, max_depth=5)

    # 情况1：标准列表 [{"docid": "...", ...}, ...]
    if isinstance(data, list):
        docids = [str(it["docid"]) for it in data if isinstance(it, dict) and "docid" in it]
        if docids:
            return docids

    # 情况2：字典里直接含 docid 或嵌套列表
    if isinstance(data, dict):
        if "docid" in data:
            return [str(data["docid"])]
        for key in ("results", "documents", "items"):
            val = data.get(key)
            if isinstance(val, list):
                docids = [str(it["docid"]) for it in val if isinstance(it, dict) and "docid" in it]
                if docids:
                    return docids

    # 情况3：仍是字符串 → 先做一次“解转义”，再试解析与正则
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    unescaped = try_unescape_string(text)

    # 再试一次结构化解析
    parsed = load_nested_json(unescaped, max_depth=2)
    if isinstance(parsed, list):
        docids = [str(it["docid"]) for it in parsed if isinstance(it, dict) and "docid" in it]
        if docids:
            return docids
    if isinstance(parsed, dict):
        if "docid" in parsed:
            return [str(parsed["docid"])]
        for key in ("results", "documents", "items"):
            val = parsed.get(key)
            if isinstance(val, list):
                docids = [str(it["docid"]) for it in val if isinstance(it, dict) and "docid" in it]
                if docids:
                    return docids

    # 最后：双正则兜底（未转义/已转义）
    out: List[str] = DOCID_REGEX_NORMAL.findall(unescaped if isinstance(unescaped, str) else text)
    if not out:
        out = DOCID_REGEX_ESCAPED.findall(text)
    # 去重保序
    return list(dict.fromkeys(out))

def parse_arguments_field(arg_field: Any) -> Any:
    """
    解析 arguments：通常是 JSON 字符串（例如 {"query": "..."}）
    """
    # 先尽力解
    parsed = load_nested_json(arg_field, max_depth=5)
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, str):
        # 再做一次解转义并尝试解析
        unesc = try_unescape_string(parsed)
        parsed2 = load_nested_json(unesc, max_depth=2)
        if isinstance(parsed2, dict):
            return parsed2
        return parsed2  # 可能还是 str，就原样返回，调用处自行处理
    return parsed

def extract_rounds(obj: Dict[str, Any], tool_name_filter: str = "search") -> List[Dict[str, Any]]:
    rounds: List[Dict[str, Any]] = []
    result = obj.get("result", [])
    round_idx = 0
    for item in result:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "tool_call":
            continue
        if tool_name_filter and item.get("tool_name") != tool_name_filter:
            continue

        round_idx += 1
        args_raw = item.get("arguments")
        args_parsed = parse_arguments_field(args_raw)
        docids = extract_docids(item.get("output"))

        rounds.append({
            "round": round_idx,
            "arguments": args_parsed,  # 尽量解析成 dict；若失败会是原始字符串
            "docids": docids,          # List[str]（可能为空）
        })
    return rounds

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help="输入 JSON 文件路径；或 '-' 表示从 stdin 读")
    ap.add_argument("-o", "--out", help="输出文件（不填则打印到 stdout）")
    ap.add_argument("--tool", default="search", help="只抽取此工具名的调用（默认：search）")
    args = ap.parse_args()

    # 读入
    if args.input == "-":
        data = sys.stdin.read()
    else:
        with open(args.input, "r", encoding="utf-8") as f:
            data = f.read()

    try:
        obj = json.loads(data)
    except json.JSONDecodeError as e:
        sys.stderr.write(f"[ERROR] 无法解析输入为 JSON：{e}\n")
        sys.exit(1)

    rounds = extract_rounds(obj, tool_name_filter=args.tool)
    out_text = json.dumps(rounds, ensure_ascii=False, indent=2)
    print(out_text)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(out_text)
    else:
        print(out_text)

if __name__ == "__main__":
    main()
