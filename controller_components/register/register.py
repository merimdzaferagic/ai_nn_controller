# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

from copy import copy
from time import sleep
import redis
from register_utils.RegisterInterface import RegisterInterface
from register_utils import messages
import sys
import json
import threading
import signal
import traceback

AIC_ID = 0

def handle_ai_app_msg(handler, msg):
    """
    Handles messages from ai_app.

    :param handler: The handler object to send/receive messages
    :param msg: The message received from ai_app
    :return: None
    """
    # Handle registration message
    if msg['msg_type'] == "register":
        print("REGISTER ai_app: ", msg['node_id'])
        try:
            handler.register_ai_app(msg['node_id'])
            # Create ack message
            ack_msg = messages.ai_app_registration_ack.copy()
            ack_msg['node_id'] = AIC_ID
            ack_msg['network_node_list'] = handler.get_network_nodes()
            ack_msg['list_of_pm'] = handler.get_list_of_pm()
            ack_msg['list_of_ctrl'] = handler.get_list_of_ctrl()
            ack_msg['node_capabilities'] = handler.get_node_capabilities()
            # Send ack to ai_app
            handler.send_msg(ack_msg)
        except Exception as e:
            print(e)
            traceback.print_exc()
            # Create error message
            err_msg = messages.err.copy()
            err_msg['node_id'] = AIC_ID
            err_msg['msg_content'] = str(e)
            # Send error message to ai_app
            handler.send_msg(err_msg)

    # Handle PM/Ctrl request message
    elif msg['msg_type'] == 'pm_ctrl_req':
        print("PM CTRL REQUEST FOR Network NODE")
        print(f"pm_ctrl_req node_id={msg['node_id']}")
        print(f"  network_node_list: {msg['network_node_list']}")
        print(f"  list_of_pm: {msg['list_of_pm']}")
        print(f"  list_of_ctrl: {msg['list_of_ctrl']}")
        try:
            handler.register_ai_app_actions(msg['node_id'], msg['network_node_list'], msg['list_of_pm'], msg['list_of_ctrl'])
            ack_msg = messages.ai_app_access_ack.copy()
            ack_msg['node_id'] = AIC_ID
            ack_msg['databus_ip'] = handler.config['databus_ip_address']
            ack_msg['ai_app_listen_port'] = handler.config['pub_measurements']
            ack_msg['ai_app_send_command_port'] = handler.config['recv_commands']
            ack_msg['ai_app_command_result_port'] = handler.config['pub_command_results']
            handler.send_msg(ack_msg)
        except Exception as e:
            print(e)
            traceback.print_exc()
            err_msg = messages.err.copy()
            err_msg['node_id'] = AIC_ID
            err_msg['msg_content'] = str(e)
            handler.send_msg(err_msg)


def handle_network_node_msg(handler, msg):
    instance = msg.get("registration_instance")
    # register network_node node on near-RT ric and share information about available PMs and CTRL
    if msg['msg_type'] == 'register':
        print("REGISTER network_node node: ", msg['node_id'])
        try:
            handler.register_network_node(msg['node_id'], instance)
            # create ack msg
            ack_msg = messages.network_node_registration_ack.copy()
            ack_msg['node_id'] = AIC_ID
            # send ack to ai_app
            handler.send_msg(ack_msg)
        except Exception as e:
            print(e)
            # create error message
            err_msg = messages.err.copy()
            err_msg['node_id'] = AIC_ID
            err_msg['msg_content'] = str(e)
            # send error message to ai_app
            handler.send_msg(err_msg)
    # # register PMs and CTRL that the ai_app is accessing
    elif msg['msg_type'] == 'pm_availability':
        print("Network Nodes sharing available PMs")
        print("pm_availability", msg['node_id'], msg['available_pms'])
        try:
            handler.register_available_pms(msg['node_id'], msg['available_pms'], instance)
            ack_msg = messages.network_node_pm_availability_ack.copy()
            ack_msg['node_id'] = AIC_ID
            ack_msg['databus_ip'] = handler.config['databus_ip_address']
            ack_msg['send_pm_port'] = handler.config['recv_measurements']
            ack_msg['recv_command_port'] = handler.config['pub_commands']
            ack_msg['send_command_result_port'] = handler.config['recv_command_results']
            handler.send_msg(ack_msg)
        except Exception as e:
            print(e)
            err_msg = messages.err.copy()
            err_msg['node_id'] = AIC_ID
            err_msg['msg_content'] = str(e)
            handler.send_msg(err_msg)
    elif msg['msg_type'] == 'ctrl_availability':
        print("Network Nodes sharing available Control Functions")
        print("ctrl_availability", msg['node_id'], msg['available_ctrls'])
        try:
            handler.register_available_ctrls(msg['node_id'], msg['available_ctrls'], msg.get('capability_metadata'), instance)
            ack_msg = messages.network_node_ctrl_availability_ack.copy()
            ack_msg['node_id'] = AIC_ID
            handler.send_msg(ack_msg)
        except Exception as e:
            print(e)
            err_msg = messages.err.copy()
            err_msg['node_id'] = AIC_ID
            err_msg['msg_content'] = str(e)
            handler.send_msg(err_msg)
    elif msg['msg_type'] == 'alive':
        print("Alive msg received from: ", msg['node_id'])
        try:
            handler.alive_network_node_update(msg['node_id'], instance)
            # handler.register_network_node(msg['node_id'])
            # create ack msg
            ack_msg = messages.network_node_alive_ack.copy()
            ack_msg['node_id'] = AIC_ID
            # send ack to ai_app
            handler.send_msg(ack_msg)
        except Exception as e:
            print(e)
            # create error message
            err_msg = messages.err.copy()
            err_msg['node_id'] = AIC_ID
            err_msg['msg_content'] = str(e)
            # send error message to ai_app
            handler.send_msg(err_msg)


def handle_msg_arrival(handler, msg):
    print(msg)
    if msg['node_type'] in ['ai_app', 'aic_app']:
        handle_ai_app_msg(handler, msg)
    elif msg['node_type'] == 'network_node':
        handle_network_node_msg(handler, msg)
    else:
        print(f"Unknown node_type: {msg['node_type']}")
        # Must send a reply to satisfy ZMQ REP pattern
        err_msg = messages.err.copy()
        err_msg['node_id'] = AIC_ID
        err_msg['msg_content'] = f"Unknown node_type: {msg['node_type']}"
        handler.send_msg(err_msg)


register = RegisterInterface()
stop = threading.Event()


class InterruptibleBackoff:
    """Keep redis-py's retry schedule, but wake promptly during teardown."""

    def __init__(self, backoff):
        self.backoff = backoff

    def reset(self):
        self.backoff.reset()

    def compute(self, failures):
        if stop.wait(self.backoff.compute(failures)):
            raise redis.ConnectionError("Register stopping")
        return 0  # The wait above already applied this delay.


def handle_msgs():
    while not stop.is_set():
        if register.consumer.poll(100) and not stop.is_set():
            handle_msg_arrival(register, register.read_msg())


def check_network_nodes_status():
    while not stop.is_set():
        try:
            nodes = register.get_network_nodes()
        except Exception as e:
            print(e)
            nodes = []
        # Errors are caught per node, so one node's error neither skips the other nodes nor the
        # sleep (a pass without it would count every node down twice).
        for node_id in nodes:
            if stop.is_set():
                break
            try:
                register.check_if_network_node_is_alive(node_id)
            except Exception as e:
                print(e)
        stop.wait(2)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    # redis-py exposes the policy but no public backoff setter. Copy it before
    # adapting the delay so other clients retain their original retry policy.
    retry = copy(getattr(register.redis_db, "get_retry", lambda: None)())
    if hasattr(retry, "_backoff") and hasattr(register.redis_db, "set_retry"):
        retry._backoff = InterruptibleBackoff(retry._backoff)
        register.redis_db.set_retry(retry)
    workers = [threading.Thread(target=target, daemon=True)
               for target in (handle_msgs, check_network_nodes_status)]
    for worker in workers:
        worker.start()
    while not stop.is_set():
        sleep(0.1)
    for worker in workers:
        worker.join(2)
        if worker.is_alive():
            raise RuntimeError("Register worker did not stop")
    register.consumer.close(0)
    register.context.term()
    register.redis_db.close()
