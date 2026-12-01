"""Generate and verify summaries offline; restart KLEE after between-round repairs."""

from examples.online_summary.run_auto import build_parser, main


def offline_parser():
    parser = build_parser()
    parser.description = __doc__
    parser.set_defaults(offline_direct_link=True, offline_rounds=3,
                        offline_checkpoint_entry=False, live_entry_summary=False)
    parser.add_argument('--restart-from-entry', dest='offline_checkpoint_entry',
                        action='store_false',
                        help='compatibility option; fresh KLEE processes are now the default')
    return parser


if __name__ == '__main__':
    main(parser=offline_parser())
