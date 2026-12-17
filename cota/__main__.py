"""Console entry point for both cota and python -m cota."""
from cota.cli.common import configure_execution_logging, configure_logging
from cota.cli.init import init
from cota.cli.main import create_argument_parser, main
from cota.cli.run import create_server_config, run, validate_ssl_files
from cota.cli.shell import shell

__all__ = [
    'main', 'create_argument_parser', 'init', 'run', 'shell', 'create_server_config',
    'validate_ssl_files', 'configure_execution_logging', 'configure_logging',
]

if __name__ == '__main__':
    main()
