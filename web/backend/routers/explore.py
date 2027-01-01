"""
web/backend/routers/explore.py
核心职责：AI 跨界视野扩展（细分赛道发散）与抖音协议实搜找对标 API 路由模块。
主要接口：
1. GET  /api/niches-exploration          读取已保存的发散赛道及数据库已覆盖领域大盘
2. POST /api/niches-exploration/refresh  调用配置的 OpenAI 接口重新生成空白细分赛道与专业找号词
3. POST /api/douyin/search               调用 DouYin_Spider 协议接口实时搜索抖音爆款视频或对标博主
4. POST /api/douyin/comments             调用已有 fetch_douyin_work_detail 协议接口拉取单条抖音视频高赞一级评论
"""

import json
import os
import sqlite3
import sys
import time
import requests
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

try:
    from web.backend.services.task_logger import create_task_run, finish_task_run
    from web.backend.services.prompt_store import get_prompt
    from web.backend.services.video_keyframes import fetch_douyin_work_detail
except ImportError:
    from services.task_logger import create_task_run, finish_task_run
    from services.prompt_store import get_prompt
    from services.video_keyframes import fetch_douyin_work_detail

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

router = APIRouter(tags=["AI Exploration & Protocol Search"])


def _normalize_cookie_input(raw_cookie: str) -> str:
    """兼容标准 Cookie 字符串及浏览器导出的 Cookie JSON 数组"""
    text = (raw_cookie or "").strip()
    if text.startswith("["):
        try:
            items = json.loads(text)
            if isinstance(items, list):
                seen = {}
                for c in items:
                    if isinstance(c, dict):
                        name = str(c.get("name", "")).strip()
                        if name:
                            seen[name] = str(c.get("value", ""))
                return "; ".join(f"{k}={v}" for k, v in seen.items())
        except Exception:
            pass
    return text


def _load_config() -> dict:
    cfg_path = os.path.join(ROOT_DIR, "data", "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


@router.get("/api/niches-exploration")
def get_niches_exploration():
    """获取当前已保存的领域探索发散结果"""
    exploration_path = os.path.join(ROOT_DIR, "data", "niches_exploration.json")
    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    covered_categories = []
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT DISTINCT category FROM bloggers WHERE category != '' AND category IS NOT NULL AND category != '待诊断' AND COALESCE(LOWER(platform), '') != 'inbox';"
            ).fetchall()
            covered_categories = [r["category"] for r in rows]
            conn.close()
        except Exception as e:
            print(f"Query covered categories failed: {e}")

    data = {"niches": []}
    if os.path.exists(exploration_path):
        try:
            with open(exploration_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"Read exploration json failed: {e}")

    data["covered"] = covered_categories
    return data


@router.post("/api/niches-exploration/refresh")
def refresh_niches_exploration():
    """触发 AI 重新对当前已有领域分类进行发散探索，破除信息茧房"""
    cfg = _load_config()
    api_key = (cfg.get("openai_api_key") or "").strip()
    base_url = (cfg.get("openai_base_url") or "https://api.openai.com/v1").strip()
    model_name = (cfg.get("openai_model_name") or "gpt-4").strip()

    if not api_key:
        raise HTTPException(status_code=400, detail="未配置 OpenAI API Key，请前往系统设置中进行配置。")

    db_path = os.path.join(ROOT_DIR, "data", "distiller.db")
    categories_list = []
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT category, COUNT(*) as cnt
                FROM bloggers
                WHERE category != '' AND category IS NOT NULL AND category != '待诊断' AND COALESCE(LOWER(platform), '') != 'inbox'
                GROUP BY category
                ORDER BY cnt DESC;
                """
            ).fetchall()
            categories_list = [f"{r['category']}" for r in rows]
            conn.close()
        except Exception as e:
            print(f"Query categories failed: {e}")

    categories_desc = ", ".join(categories_list) if categories_list else "暂无数据"

    # 读取上一次已推荐赛道名用于去重
    exploration_path = os.path.join(ROOT_DIR, "data", "niches_exploration.json")
    prev_names = []
    if os.path.exists(exploration_path):
        try:
            with open(exploration_path, "r", encoding="utf-8") as f:
                prev_data = json.load(f)
                prev_names = [n.get("name", "") for n in prev_data.get("niches", []) if n.get("name")]
        except Exception:
            pass
    exclude_hint = f"\n5. 请尽量避开上一批已经推荐过的赛道：{', '.join(prev_names)}。" if prev_names else ""

    system_prompt = get_prompt(
        "explore_niche_system",
        (
            "你是一个顶尖的自媒体商业洞察与流量对标专家。你非常擅长通过对比不同垂直领域的流量和变现模式，为创作者提供破茧和发散灵感。"
            "请以严格的 JSON 格式输出，并且保证返回的 JSON 结构合法，不需要任何 ```json 包裹，直接输出 JSON 纯文本。"
        ),
    )

    user_prompt = f"""
用户目前在数据库里已录入的对标账号主要覆盖以下内容领域：
{categories_desc}

请帮用户分析并“扩展视野”：
1. 识别出用户目前能力圈已覆盖的方向与特征。
2. 探索并推荐 4 到 6 个目前数据库中**没有**录入的、具有高商业变现潜力或内容吸粉价值的垂直细分赛道。
3. 这些推荐赛道必须严格遵循以下【双轨发散机制】进行分配：
   - 【能力圈延展建议 (Niche Extension，占比约 60%，如 3 个推荐)】：与用户已有的商业、AI、宠物医疗等领域具有一定的技术/商业逻辑联系，采用“已有优势交叉”或“变现模式平移”来探索相关的垂直人群、垂直类目或细分产品。
   - 【破茧跨界灵感建议 (Niche Breakout，占比约 40%，如 2 个推荐)】：与用户当前已有领域完全不相关。必须是能够提供全新跨界商业灵感的垂直细分赛道，严禁使用“娱乐八卦”、“大众新闻”、“搞笑段子”等缺乏核心商业变现闭环的泛大类。必须是有独特变现模式、高客单价或巧妙内容套路的小众细分领域（例如“中古奢侈品鉴宝”、“客制化机械键盘”等）。
4. 对于每个推荐的细分赛道，必须提供：
   - 领域名字 (大白话，简单易懂，杜绝空洞的形容词和形式主义大词)。
   - 赛道属性 (如：“垂直人群”、“垂直类目” 或 “垂直产品”)。
   - 策略类型 (必须是 “能力圈延展” 或 “破茧跨界灵感”)。
   - 商业描述 (大白话一句话说明这个方向在做什么生意，如何变现，不搞官腔)。
   - 5 到 8 个【专业硬核搜索词】。这些词不能是“文玩”、“医美”等宏观的类目词。必须是该赛道精准的用户、博主在交流和做内容时使用的【专业技术词、产品精细规格、具体项目名称或垂类名词】。用户在抖音/小红书搜索这些词时能极度精准地搜到这一垂直赛道的主体内容，进而顺藤摸瓜找到新对标账号。{exclude_hint}

请返回如下 JSON 格式：
{{
  "niches": [
    {{
      "name": "领域名字",
      "type": "垂直人群 / 垂直类目 / 垂直产品",
      "strategy_type": "能力圈延展 / 破茧跨界灵感",
      "business": "变现模式的大白话阐述",
      "keywords": ["精准项目或产品词1", "精准项目或产品词2", "精准项目或产品词3", "精准项目或产品词4", "精准项目或产品词5"]
    }}
  ]
}}
"""

    url = base_url.strip()
    if not url.endswith("/chat/completions"):
        url = url + ("chat/completions" if url.endswith("/") else "/chat/completions")

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.75,
        "response_format": {"type": "json_object"},
    }

    started_ts = time.time()
    run_id = create_task_run(
        category="ai_gen",
        task_type="niches_explore",
        task_label="AI 探索发散",
        target_name="空白细分赛道",
        engine="api",
        model_name=model_name,
        status="running",
        input_data={
            "covered_categories": categories_list[:15],
            "exclude_count": len(prev_names),
            "base_url": base_url,
        },
    )

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=90.0)
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail=f"LLM 接口返回失败 ({response.status_code}): {response.text}")

        result_json = response.json()
        choice_content = result_json["choices"][0]["message"]["content"]
        parsed_data = json.loads(choice_content)

        os.makedirs(os.path.dirname(exploration_path), exist_ok=True)
        with open(exploration_path, "w", encoding="utf-8") as f:
            json.dump(parsed_data, f, ensure_ascii=False, indent=4)

        niches = parsed_data.get("niches") or []
        names = [str(n.get("name") or "").strip() for n in niches if isinstance(n, dict) and n.get("name")]
        finish_task_run(
            run_id,
            status="success",
            summary=f"生成 {len(niches)} 个细分赛道：{', '.join(names[:4])}",
            output_data={"niches_count": len(niches), "niches": names, "nav_tab": "explore"},
            started_ts=started_ts,
        )
        return parsed_data
    except requests.exceptions.Timeout:
        finish_task_run(run_id, status="timeout", error_msg="请求大模型 API 超时", started_ts=started_ts)
        raise HTTPException(status_code=504, detail="请求大模型 API 超时，请检查 base_url 或代理网络。")
    except json.JSONDecodeError as je:
        finish_task_run(run_id, status="failed", error_msg=f"解析 LLM 返回的 JSON 失败: {je}", started_ts=started_ts)
        raise HTTPException(status_code=502, detail=f"解析 LLM 返回的 JSON 失败: {str(je)}")
    except HTTPException as he:
        finish_task_run(run_id, status="failed", error_msg=str(he.detail), started_ts=started_ts)
        raise
    except Exception as e:
        finish_task_run(run_id, status="failed", error_msg=str(e), started_ts=started_ts)
        raise HTTPException(status_code=500, detail=f"执行探索异常: {str(e)}")


class DouyinSearchRequest(BaseModel):
    keyword: str
    search_type: str = "video"  # "video" 或 "user"
    sort_type: str = "0"        # 0 综合, 1 最多点赞, 2 最新发布
    publish_time: str = "0"     # 0 不限, 1 一天内, 7 一周内, 180 半年内


@router.post("/api/douyin/search")
def douyin_protocol_search(body: DouyinSearchRequest):
    """通过隔离子进程调用 DouYin_Spider 协议接口实时搜索抖音对标视频或博主"""
    import subprocess

    keyword = (body.keyword or "").strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="搜索关键词不能为空")

    script_path = os.path.join(ROOT_DIR, "scripts", "pachopngjiaoben", "douyin_protocol_search.py")
    if not os.path.exists(script_path):
        raise HTTPException(status_code=500, detail="未找到协议搜索脚本 douyin_protocol_search.py")

    search_type = body.search_type if body.search_type in ("video", "user") else "video"
    started_ts = time.time()
    run_id = create_task_run(
        category="crawl",
        task_type="douyin_search",
        task_label="抖音协议实搜",
        target_name=keyword,
        engine="protocol",
        model_name=search_type,
        status="running",
        input_data={
            "keyword": keyword,
            "search_type": search_type,
            "sort_type": body.sort_type or "0",
            "publish_time": body.publish_time or "0",
        },
    )

    cmd = [
        sys.executable,
        script_path,
        "--keyword", keyword,
        "--type", search_type,
        "--sort", body.sort_type or "0",
        "--publish-time", body.publish_time or "0",
    ]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=45,
        )
        # 取最后一行有效 JSON 输出（忽略第三方库可能打印的日志行）
        stdout_lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        payload = None
        for line in reversed(stdout_lines):
            if line.startswith("{") and line.endswith("}"):
                try:
                    payload = json.loads(line)
                    break
                except Exception:
                    continue

        if not payload:
            err_msg = (proc.stderr or proc.stdout or "协议搜索子进程无有效返回").strip()[:300]
            raise HTTPException(status_code=502, detail=err_msg)

        if payload.get("status") != "success":
            raise HTTPException(status_code=502, detail=payload.get("detail") or "协议搜索失败")

        items_list = payload.get("results") or payload.get("items") or payload.get("users") or payload.get("videos") or []
        cnt = len(items_list) if isinstance(items_list, list) else int(payload.get("count") or 0)
        finish_task_run(
            run_id,
            status="success",
            summary=f"搜索『{keyword}』返回 {cnt} 条结果",
            output_data={"result_count": cnt, "search_type": search_type, "nav_tab": "explore"},
            started_ts=started_ts,
        )
        return payload
    except subprocess.TimeoutExpired:
        finish_task_run(run_id, status="timeout", error_msg="抖音协议搜索超时 (>45s)", started_ts=started_ts)
        raise HTTPException(status_code=504, detail="抖音协议搜索超时，请检查网络连接或代理配置。")
    except HTTPException as he:
        finish_task_run(run_id, status="failed", error_msg=str(he.detail), started_ts=started_ts)
        raise
    except Exception as e:
        finish_task_run(run_id, status="failed", error_msg=str(e), started_ts=started_ts)
        raise HTTPException(status_code=500, detail=f"协议搜索异常: {str(e)}")


class DouyinCommentsRequest(BaseModel):
    url: str = ""
    aweme_id: str = ""
    max_comments: int = 20


@router.post("/api/douyin/comments")
def douyin_work_comments(body: DouyinCommentsRequest):
    """复用已有 fetch_douyin_work_detail 拉取单条抖音视频高赞一级评论（默认前 20 条，上限 50）。"""
    raw_url = (body.url or "").strip()
    aweme_id = (body.aweme_id or "").strip()
    if not raw_url and not aweme_id:
        raise HTTPException(status_code=400, detail="url 和 aweme_id 至少传一个")
    target_url = raw_url or f"https://www.douyin.com/video/{aweme_id}"
    limit = max(1, min(50, int(body.max_comments or 20)))

    cfg = _load_config()
    started_ts = time.time()
    run_id = create_task_run(
        category="crawl",
        task_type="douyin_comments",
        task_label="抖音评论抓取",
        target_name=aweme_id or target_url[:80],
        engine="protocol",
        model_name=f"top{limit}",
        status="running",
        input_data={"target_url": target_url, "max_comments": limit},
    )
    try:
        detail = fetch_douyin_work_detail(target_url, cfg, fetch_comments=True, max_comments=limit)
        comments = list(detail.get("comments") or [])
        finish_task_run(
            run_id,
            status="success",
            summary=f"抓取评论 {len(comments)} 条",
            output_data={"aweme_id": detail.get("aweme_id") or "", "count": len(comments)},
            started_ts=started_ts,
        )
        return {
            "status": "success",
            "aweme_id": detail.get("aweme_id") or "",
            "work_url": detail.get("work_url") or target_url,
            "title": detail.get("title") or "",
            "author": detail.get("author") or "",
            "statistics": detail.get("statistics") or {},
            "count": len(comments),
            "comments": comments,
            "comments_error": detail.get("comments_error") or "",
        }
    except HTTPException as he:
        finish_task_run(run_id, status="failed", error_msg=str(he.detail), started_ts=started_ts)
        raise
    except RuntimeError as re_err:
        finish_task_run(run_id, status="failed", error_msg=str(re_err), started_ts=started_ts)
        raise HTTPException(status_code=502, detail=str(re_err))
    except Exception as e:
        finish_task_run(run_id, status="failed", error_msg=str(e), started_ts=started_ts)
        raise HTTPException(status_code=500, detail=f"抓取抖音评论异常: {str(e)}")

