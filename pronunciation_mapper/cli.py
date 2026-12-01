"""
발음 매퍼 명령행 인터페이스
"""
import argparse
import sys
import json
from .mapper import PronunciationMapper
from .utils import load_mappings_from_file, save_mappings_to_file, get_cache_path
from .v2 import AgenticPronunciationMapper, LOCAL_PRESETS, get_local_preset, list_local_presets


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == 'mcp':
        from .mcp_server import main as mcp_main

        return mcp_main(raw_argv[1:])

    parser = argparse.ArgumentParser(description='발음 유사도 기반 매핑 도구')

    # 서브커맨드 설정
    subparsers = parser.add_subparsers(dest='command', help='실행할 명령')

    # 단어 매핑 명령
    map_word_parser = subparsers.add_parser('map-word', help='단일 단어 매핑')
    map_word_parser.add_argument('word', help='매핑할 단어')
    map_word_parser.add_argument('--db-terms', '-d', help='DB 용어 파일(.json)')
    map_word_parser.add_argument('--threshold', '-t', type=float, help='유사도 임계값')

    # 문장 매핑 명령
    map_sentence_parser = subparsers.add_parser('map-sentence', help='문장 내 단어 매핑')
    map_sentence_parser.add_argument('sentence', help='매핑할 문장')
    map_sentence_parser.add_argument('--db-terms', '-d', help='DB 용어 파일(.json)')
    map_sentence_parser.add_argument('--threshold', '-t', type=float, help='유사도 임계값')

    # V2 agentic rewrite 명령
    rewrite_parser = subparsers.add_parser('rewrite', aliases=['rewrite-v2'], help='V2 agentic Query Rewriting')
    rewrite_parser.add_argument('sentence', help='매핑할 문장')
    rewrite_parser.add_argument('--db-terms', '-d', help='DB 용어 파일(.json)')
    rewrite_parser.add_argument('--threshold', '-t', type=float, help='fallback 유사도 임계값')
    rewrite_parser.add_argument(
        '--provider',
        choices=['azure', 'ollama', 'mlx'],
        default=None,
        help='AI provider (기본: preset 지정 시 해당 provider, 아니면 azure)',
    )
    rewrite_parser.add_argument(
        '--preset',
        choices=sorted(LOCAL_PRESETS),
        default=None,
        help='로컬 Ollama/MLX 프리셋 (예: ollama-qwen3.5, mlx-gemma4)',
    )
    rewrite_parser.add_argument('--model', help='Foundry deployment, Ollama model 또는 MLX model 이름')
    rewrite_parser.add_argument('--endpoint', help='Foundry project endpoint, Ollama host 또는 MLX base_url')
    rewrite_parser.add_argument(
        '--fallback', choices=['heuristic', 'original', 'raise'], default='heuristic',
        help='provider 실패 정책 (기본: heuristic)',
    )
    rewrite_parser.add_argument('--min-confidence', type=float, default=0.55, help='교체를 적용할 최소 모델 confidence')
    rewrite_parser.add_argument('--json', action='store_true', help='상세 결과를 JSON으로 출력')

    # 로컬 프리셋 조회 명령
    presets_parser = subparsers.add_parser('presets', help='로컬 Ollama/MLX 프리셋 목록 출력')
    presets_parser.add_argument('--json', action='store_true', help='JSON으로 출력')

    # MCP stdio 서버 명령 (인자를 pronunciation_mapper.mcp_server.main으로 위임)
    mcp_parser = subparsers.add_parser(
        'mcp',
        help='경량 stdio MCP 서버 실행 (normalize_asr_query)',
        add_help=False,
    )
    mcp_parser.add_argument('mcp_args', nargs=argparse.REMAINDER)

    # 매핑 추가 명령
    add_mapping_parser = subparsers.add_parser('add-mapping', help='사용자 정의 매핑 추가')
    add_mapping_parser.add_argument('source', help='원본 단어')
    add_mapping_parser.add_argument('target', help='대상 단어')
    add_mapping_parser.add_argument('--save', '-s', action='store_true', help='매핑을 캐시에 저장')

    args = parser.parse_args(raw_argv)

    # 명령어가 지정되지 않은 경우 도움말 출력
    if not args.command:
        parser.print_help()
        return 1

    if args.command == 'mcp':
        from .mcp_server import main as mcp_main

        return mcp_main(args.mcp_args)

    if args.command == 'presets':
        presets = list_local_presets()
        if args.json:
            print(json.dumps([preset.to_dict() for preset in presets], ensure_ascii=False, indent=2))
        else:
            for preset in presets:
                print(f"{preset.name:<16} provider={preset.provider:<6} model={preset.model} ({preset.base_url})")
        return 0

    # DB 용어 로드
    db_terms = []
    file_mappings = {}
    if hasattr(args, 'db_terms') and args.db_terms:
        try:
            with open(args.db_terms, 'r', encoding='utf-8') as f:
                db_config = json.load(f)
                if isinstance(db_config, list):
                    db_terms = db_config
                elif isinstance(db_config, dict) and 'terms' in db_config:
                    db_terms = db_config['terms']
                    if isinstance(db_config.get('mappings'), dict):
                        file_mappings = dict(db_config['mappings'])
        except Exception as e:
            print(f"DB 용어 파일 로드 오류: {str(e)}")
            return 1
    else:
        # 기본 DB 용어
        db_terms = [
            "customer", "product", "transaction",
            "payment", "shipping", "invoice",
            "ground", "cloud", "server",
            "데이터베이스", "테이블", "필드",
            "인덱스", "쿼리", "트랜잭션"
        ]

    # 사용자 매핑 로드
    cache_path = get_cache_path()
    custom_mappings = load_mappings_from_file(cache_path)
    if file_mappings:
        custom_mappings = {**custom_mappings, **file_mappings}

    # 매퍼 초기화
    threshold = args.threshold if hasattr(args, 'threshold') and args.threshold is not None else None
    mapper = PronunciationMapper(db_terms, threshold=threshold, custom_mappings=custom_mappings)

    # 명령 실행
    if args.command == 'map-word':
        result, score = mapper.find_closest_term(args.word)
        print(f"{args.word} → {result} (유사도: {1-score:.2f})")

    elif args.command == 'map-sentence':
        result = mapper.map_sentence(args.sentence)
        print(f"원문: {args.sentence}")
        print(f"매핑: {result}")

    elif args.command in {'rewrite', 'rewrite-v2'}:
        provider_options = {}
        effective_provider = args.provider
        if args.preset:
            preset_obj = get_local_preset(args.preset)
            provider_options['preset'] = args.preset
            if effective_provider is None:
                effective_provider = preset_obj.provider
        elif effective_provider is None:
            effective_provider = 'azure'
        if args.model:
            provider_options['model'] = args.model
        if args.endpoint:
            if effective_provider == 'azure':
                provider_options['endpoint'] = args.endpoint
            elif effective_provider == 'mlx':
                provider_options['base_url'] = args.endpoint
            else:
                provider_options['host'] = args.endpoint
        try:
            v2_mapper = AgenticPronunciationMapper(
                db_terms,
                custom_mappings=custom_mappings,
                provider=effective_provider,
                provider_options=provider_options,
                threshold=threshold,
                minimum_confidence=args.min_confidence,
                fallback_strategy=args.fallback,
            )
        except Exception as error:
            print(f"V2 rewrite 오류: {error}", file=sys.stderr)
            return 1
        try:
            result = v2_mapper.rewrite_sync(args.sentence)
        except Exception as error:
            print(f"V2 rewrite 오류: {error}", file=sys.stderr)
            return 1
        finally:
            v2_mapper.close()
        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(f"원문: {result.original_text}")
            print(f"매핑: {result.rewritten_text}")
            print(f"provider: {result.provider} (fallback={result.fallback_used})")

    elif args.command == 'add-mapping':
        mapper.add_custom_mapping(args.source, args.target)
        print(f"매핑 추가: {args.source} → {args.target}")

        if args.save:
            custom_mappings[args.source] = args.target
            save_mappings_to_file(custom_mappings, cache_path)
            print(f"매핑이 저장됨: {cache_path}")

    return 0

if __name__ == "__main__":
    sys.exit(main())
