"""Value-free parse errors for commands handling private configuration."""
import argparse


class PrivateArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse includes rejected values in unknown-option, choice and type errors.
        super().error("invalid arguments (see --help)")
