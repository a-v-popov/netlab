(netlab-test)=
# Test Virtual Lab Installation

**netlab test** libvirt- or containerlab-based virtual lab installation. It creates a simple virtual lab using Linux VMs or FRR containers, starts the lab, deploys initial configurations, destroys the lab, and cleans up.

## Usage

```text
usage: netlab test [-h] [-w WORKDIR] [-v] [--keep-on-failure]
                   {clab,grpc,libvirt,podman}

Test virtual lab installation

positional arguments:
  {clab,grpc,libvirt,podman}
                        Run tests for the specified provider/environment

options:
  -h, --help            show this help message and exit
  -w WORKDIR, --work-directory WORKDIR
                        Working directory (default: test)
  -v, --verbose         Verbose logging
  --keep-on-failure     Leave the lab and the working directory in place if
                        the test fails
```

You can execute these tests:

| Name | Tests |
|------|---------------|
| clab | Docker and containerlab using FRR Docker containers |
| grpc | Docker, containerlab, and gRPC libraries using SR Linux Docker containers |
| libvirt | Vagrant and libvirt using Linux virtual machines |
| podman | Podman and containerlab using FRR podman containers |

(netlab-test-procedure)=
## Testing Procedure

**netlab test** command:

* Checks whether the selected virtualization provider is installed;
* Creates a working directory (default: `test`, change it with the `-w` option; the command fails if the directory already exists) and copies the sample lab topology containing three routers and a few links into that directory;
* Executes **netlab up** to create configuration files, start the lab, and configure network devices.
* Destroys the lab with **netlab down**
* Cleans up the working directory

## Test Failures

When **netlab up** or **netlab down** fails, or when you interrupt them with Ctrl-C, **netlab test** by default removes the lab with **netlab down --cleanup --force**, deletes the working directory, and exits with status 1:

* When the standard input is a terminal, **netlab test** waits for you to press RETURN (or Ctrl-D) before starting the cleanup, giving you a chance to copy the error messages. Press Ctrl-C to leave the lab and the working directory in place.
* When the standard input is not a terminal (for example, in a CI pipeline or a script), the cleanup starts immediately.

Use the `--keep-on-failure` option to leave a failed lab and its working directory in place for inspection. **netlab test** prints the path of the working directory; to remove the lab, execute **netlab down --cleanup --force** in that directory, then delete it.
