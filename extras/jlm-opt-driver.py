#!/usr/bin/env python3
import sys
import os
import subprocess
import tempfile
from pathlib import Path

"""
Drop-in replacement for a compiler driver like clang.
For compilation of single C files (-c), the command is converted into a clang + opt + jlm-opt + llc pipeline.

See the --help text
"""

def get_pipelines():
    CLANG_FLAGS = ["-Os", "-Xclang", "-disable-llvm-passes", "-fno-vectorize", "-fno-slp-vectorize", "-fno-inline"]
    OPT_FLAGS = ["-passes=sroa<modify-cfg>"]
    JLM_OPT_FLAGS = ["--CommonNodeElimination", "--InvariantValueRedirection", "--DeadNodeElimination", "--NodeReduction", "--DeadNodeElimination", "--RvsdgTreePrinter", "--AAAndersenRegionAware", "--DeadNodeElimination", "--NodeReduction", "--StoreValueForwarding"]
    for _ in range(3):
        JLM_OPT_FLAGS.extend(["--NodeHoisting", "--CommonNodeElimination", "--IOBarrierElimination", "--StoreValueForwarding"])
    JLM_OPT_FLAGS.extend(["--CommonNodeElimination", "--InvariantValueRedirection", "--NodeReduction", "--DeadNodeElimination"])
    LLC_FLAGS = ["--relocation-model=pic", "-filetype=obj", "-O2"]
    #CLANG_LINK_FLAGS = []

    return {
        "sroa-raw-full": {
            "clang": CLANG_FLAGS,
            "opt": OPT_FLAGS,
            "jlm-opt": JLM_OPT_FLAGS,
            "llc": LLC_FLAGS,
            #"clang-link": CLANG_LINK_FLAGS
        },
        "O3-raw-full": {
            "clang": ["-O3"],
            "opt": None, # Skip opt
            "jlm-opt": JLM_OPT_FLAGS,
            "llc": LLC_FLAGS,
            #"clang-link": CLANG_LINK_FLAGS
        }
    }
PIPELINE_FLAGS = get_pipelines()
DEFAULT_PIPELINE = "sroa-raw-full"

class Options:
    def __init__(self):
        self.clang = "clang-18"
        self.opt = "opt-18"
        self.llc = "llc-18"
        self.jlm_opt = "jlm-opt"
        #self.clang_link = "clang++-18"
        self.pipeline = DEFAULT_PIPELINE

        self.verbose = False

        # Assigned when processing driver flags
        self.clang_flags = None
        self.opt_flags = None
        self.jlm_opt_flags = None
        self.llc_flags = None
        #self.clang_link_flags = None

    def process_driver_flags(self, flags):
        """
        :param flags: the list of all flags given to the invocation
        :return: flags left over for the C compiler
        """
        pipeline, flags = extract_flag_with_argument(flags, "--jlm-opt-driver-pipeline")
        llvmbin, flags = extract_flag_with_argument(flags, "--jlm-opt-driver-llvmbin")
        jlm_opt, flags = extract_flag_with_argument(flags, "--jlm-opt-driver-jlm-opt")

        if pipeline is not None:
            self.pipeline = pipeline
        if llvmbin is not None:
            llvmbin = Path(llvmbin).absolute()
            if not llvmbin.is_dir():
                raise ValueError(f"The given llvm bin dir is not a directory: {llvmbin}")
            self.clang = llvmbin / "clang"
            self.opt = llvmbin / "opt"
            self.llc = llvmbin / "llc"
            self.clang_link = llvmbin / "clang++"
        if jlm_opt is not None:
            if "/" in jlm_opt:
                jlm_opt = Path(jlm_opt).absolute()
                if not jlm_opt.is_file():
                    raise ValueError(f"specified jlm-opt binary does not exist: {jlm_opt}")
            self.jlm_opt = jlm_opt

        if self.pipeline not in PIPELINE_FLAGS:
            raise ValueError(f"Unknown pipeline: {pipeline}")

        pipline_flags = PIPELINE_FLAGS[self.pipeline]
        self.clang_flags = pipline_flags["clang"]
        self.opt_flags = pipline_flags["opt"]
        self.jlm_opt_flags = pipline_flags["jlm-opt"]
        self.llc_flags = pipline_flags["llc"]
        #self.clang_link_flags = pipline_flags["clang-link"]

        # Return remaining flags
        return flags

    def print_help_text(self):
        print(f"Usage: {sys.argv[0]} [options] <C compiler invocation>")
        print("Executes the given C compilation command, using jlm-opt as a replacement for optimizations")
        print("")
        print("    Options:")
        print("    --jlm-opt-driver-pipeline <pipeline>      Pick pipeline. One of:")
        for name in PIPELINE_FLAGS:
            print(f"        {name}" + (" [Default]" if name==DEFAULT_PIPELINE else ""))
        print("    --jlm-opt-driver-llvmbin <llvm bindir>    The folder containing clang,opt,llc")
        print("    --jlm-opt-driver-jlm-opt <jlm-opt path>   The full path to the jlm-opt binary")
        print("")
        print("Other flags are passed along to the clang invocation, except optimization and debug options")

options = Options()

# When standalone, the next argument belongs to it
FLAGS_WITH_ARGUMENTS = [
    "-I",
    "-include",
    "-D",
    "-o",
    "-x",
    "-MF",
    "-MT",
    # jlm-opt-driver flags
    "--jlm-opt-driver-pipeline"
    "--jlm-opt-driver-llvmbin"
    "--jlm-opt-driver-jlm-opt"
]

# Flags skipped for C compilation
SKIP_CFLAGS = [
    "-O",
    "-O0",
    "-O1",
    "-O2",
    "-O3",
    "-Os",
    "-Oz",
    "-Ofast",
    "-g",
    "-g1",
    "-g2",
    "-g3",
    "-ggdb0",
    "-ggdb1",
    "-ggdb2",
    "-ggdb3",
    "--debug",
    "-gdwarf",
    "-gdwarf-1",
    "-gdwarf-2",
    "-gdwarf-3",
    "-gdwarf-4",
    "-gdwarf-5",
    "-gdwarf32",
    "-gdwarf64",
    "-gfull",
    ]

def extract_flags_and_positional(args):
    """
    Extracts positional arguments and flags, placing them in two lists

    For single options, returns them as a string.
    Options with arguments, like -o file and -o=file, are extracted to tuples
    ("-o", " ", "file") and ("-o", "=", "file"), respectively
    """
    flags = []
    positional = []
    flag_in_progress = None
    for arg in args:
        if arg.startswith("-"):
            if arg in FLAGS_WITH_ARGUMENTS:
                flag_in_progress = arg
                continue

            if "=" in arg:
                pos = arg.find("=")
                flags.append((arg[:pos], "=", arg[pos+1:]))
                continue

            # Just a regular flag
            flags.append(arg)
        elif flag_in_progress is not None:
            flags.append((flag_in_progress, " ", arg))
            flag_in_progress = None
        else:
            positional.append(arg)

    if flag_in_progress is not None:
        raise ValueError(f"command ended with option that takes an argument: {args}")

    return flags, positional

def extract_flag_with_argument(flags, flag_to_find):
    """
    Finds a flag if it exists, removes it, and extracts its value.
    For flags without arguments, the value is True for found.
    Flags not found yield None.
    Multiple different values for the same flag raises a ValueError

    :param flag_to_find: the flag (or a list of flags) to extract.

    Returns (value/True/None, flags left)
    """
    if not isinstance(flag_to_find, list):
        flag_to_find = [flag_to_find]

    flags_left = []
    value_found = []

    for flag in flags:
        if isinstance(flag, tuple):
            key, sep, value = flag
            if key in flag_to_find:
                value_found.append(value)
                continue
        else:
            if flag in flag_to_find:
                value_found.append(true)
                continue

        flags_left.append(flag)

    if len(value_found) > 1:
        # This is fine if they all have the same value
        if any(x != value_found[0] for x in value_found):
            raise ValueError(f"Multiple different values provided for flag(s) {flag_to_find}: {value_found}")
    if value_found:
        return value_found[0], flags_left

    return None, flags_left

def reassemble_flag(flag, skip_flags=[]):
    if isinstance(flag, tuple):
        key, sep, value = flag
        if key in skip_flags:
            return []
        if sep == " ":
            return [key, value]
        else:
            assert sep == "="
            return [f"{key}={value}"]

    assert isinstance(flag, str)
    if flag not in skip_flags:
        return [flag]

    return []

def reassemble_flags(flags, skip_flags=[]):
    """
    Converts a list of extracted flags, e.g.
        ["-g", ("-I", " ", "path"), ("-std", "=", "c17")]
    back into a flat list of arguments, like:
        ["-g", "-I", "path", "-std=c17"]

    Also takes a list of flags that should be skipped
    """

    result_flags = []
    for flag in flags:
        result_flags.extend(reassemble_flag(flag, skip_flags=skip_flags))
    return result_flags

def execute_command(command):
    """
    Runs the given command in the current working directory
    """

    # Convert all parts to strings
    command = [str(part) for part in command]

    textual = ' '.join(f'"{part}"' if ' ' in part else part for part in command)
    if options.verbose:
        print(textual)

    try:
        subprocess.run(command, check=True)
    except subprocess.CalledProcessError as e:
        print(f"{sys.argv[0]}: subcommand failed with return code {e.returncode}: {textual}")
        raise

def execute_intercepted_command(input_file, flags):
    """
    Convert the input_file to an .o file optimized by jlm-opt
    """

    stem = Path(input_file).stem

    output_file, flags = extract_flag_with_argument(flags, ["-o", "--output"])
    # When no output file is specified, create one in the cwd using the stem of the input file
    # This is the behavior of clang as well
    if output_file is None:
        output_file = stem + ".o"

    # Extract the flags to keep from the original clang invocation, as a list of strings
    cflags = reassemble_flags(flags, SKIP_CFLAGS)

    with tempfile.TemporaryDirectory() as tmpdir_str:
        tmpdir = Path(tmpdir_str)
        clang_out = tmpdir / (stem + "-clang.ll")
        opt_out = tmpdir / (stem + "-opt.ll")
        jlm_opt_out = tmpdir / (stem + "-jlm-opt.ll")

        commands = []

        clang_command = [options.clang, "-c", "-S", "-emit-llvm", *cflags, *options.clang_flags, input_file, "-o", clang_out]
        commands.append(clang_command)

        if options.opt_flags is not None:
            opt_command = [options.opt, "-S", *options.opt_flags, clang_out, "-o", opt_out]
            commands.append(opt_command)
        else:
            opt_out = clang_out

        if options.jlm_opt_flags is not None:
            jlm_opt_command = [options.jlm_opt, *options.jlm_opt_flags, opt_out, "-o", jlm_opt_out]
            commands.append(jlm_opt_command)
        else:
            jlm_opt_out = opt_out

        llc_command = [options.llc, *options.llc_flags, jlm_opt_out, "-o", output_file]
        commands.append(llc_command)

        for command in commands:
            execute_command(command)

def main():
    args = sys.argv[1:]

    flags, positional = extract_flags_and_positional(args)

    # Find flags intended for the driver, process them and remove them
    flags = options.process_driver_flags(flags)

    # Print help text if asked
    if "-h" in flags or "--help" in flags:
        options.print_help_text()
        return

    # If we are asked for the compiler version, add a prefix to clang's version output
    if "-v" in flags or "--version" in flags:
        print("jlm-opt-driver.py using clang: ", end="", flush=True)
        execute_command([options.clang, "-v"])
        return

    if "-c" not in flags:
        raise ValueError("jlm-opt-driver.py is not a linker wrapper (for now)")

    if len(positional) > 1:
        extracted, _ = extract_flag_with_argument(flags, ["-o", "--output"])
        if extracted is not None:
            raise ValueError("Multiple input files is not supported when -o is supplied")

    for input_file in positional:
        execute_intercepted_command(input_file, flags)

if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode)
