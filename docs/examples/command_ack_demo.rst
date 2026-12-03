Command ACK/NACK Demo
====================

The demo node (ID 91) explicitly supports acknowledgments. Its ``DEMO_APPLY``
handler returns an ACK for ``action=apply`` and a structured NACK for
``action=reject``. The demo application also opts in and prints its
``on_command_result`` callbacks.

Start the normal repository Docker stack, then run:

.. code-block:: bash

   ./scripts/demo_command_acknowledgments.sh

The script starts only the demo node and app on the existing Docker network,
starts the app control loop, and prints two receipt queries. The first has
``status: acknowledged``; the second has ``status: nacked`` and the node's
reason. Both commands initially return ``pending`` from the control endpoint.
