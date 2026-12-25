# network-labs

Networking labs built with FRR and containerlab.

- [01-dual-homed-edge](01-dual-homed-edge/): an enterprise edge with two ISPs

## Usage

You need Docker and Python 3. containerlab runs in a privileged container, so there is nothing
else to install.

    ./lab up 01-dual-homed-edge
    ./lab test 01-dual-homed-edge
    ./lab cli edge1          # router CLI
    ./lab sh client          # shell on a node
    ./lab down 01-dual-homed-edge
