"""Keep local user and checkout paths out of __FILE__ in distributed images."""
from pathlib import Path

Import("env")

for folder, label in ((Path.home(), "home"), (Path(env.subst("$PROJECT_DIR")), "firmware")):
    env.Append(CCFLAGS=["-ffile-prefix-map=" + folder.as_posix() + "=" + label])
