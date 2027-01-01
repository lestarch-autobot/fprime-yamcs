""" Tests for fprime_yamcs.__main__: launcher argument handling and configuration rewriting

@author LeStarch

Copyright 2026 LeStarch

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""
import json
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from fprime_gds.executables.apps import CustomDataHandlers, GdsApp, GdsFunction, GdsStandardApp
from fprime_gds.executables.cli import ParserBase
from fprime_gds.plugin.system import Plugins

from fprime_yamcs import __main__ as main_module
from fprime_yamcs.__main__ import (
    LAUNCHER_PLUGIN_CATEGORIES,
    SECONDARY_PORT_STRIDE,
    TC_FRAME_LINK,
    TM_FRAME_LINK,
    TM_PACKET_LINK,
    XTCE_ROOT_CONTAINER,
    YamcsParser,
    YamcsPluginArgumentParser,
    anchor_relative_mdb_paths,
    check_comm_bridge_ports,
    check_communication_selection,
    comm_bridge_arguments,
    configure_cfdp,
    gds_plugin_classes,
    deployment_app_launchers,
    configure_secondary_spacecraft,
    get_dictionary_constant,
    launch_comm_bridge,
    launch_deployment_app,
    launch_gds_plugins,
    launch_secondary_comm_bridges,
    launch_yamcs_maven,
    needs_comm_bridge,
    plugin_namespace,
    supports_data_transport,
    wait_for_yamcs,
    secondary_comm_bridge_arguments,
    secondary_ports,
    without_options,
)
from fprime_yamcs.dictionary import deployment_name

DICTIONARY = Path("/deploy/dict/RefTopologyDictionary.json")


def make_args(tmp_path, **overrides):
    """Build a parsed-argument namespace with valid defaults"""
    values = {
        "yamcs_config_dir": tmp_path,
        "yamcs_web_extension_dirs": [],
        "yamcs_plugin_jars": [],
        "yamcs_sdls_key_file": None,
        "yamcs_sdls_spi": 1,
        "secondary_dictionary": [],
        "secondary_bridge_arguments": [],
    }
    values.update(overrides)
    return Namespace(**values)


def write_dictionary(path, deployment, spacecraft_id, frame_size=1024):
    """Write a minimal F Prime dictionary carrying the constants the launcher reads"""
    path.write_text(json.dumps({
        "metadata": {"deploymentName": deployment},
        "constants": [
            {"qualifiedName": "ComCfg.SpacecraftId", "value": spacecraft_id},
            {"qualifiedName": "ComCfg.TmFrameFixedSize", "value": frame_size},
        ],
    }))
    return path


class TestHandleArguments:
    """YamcsParser.handle_arguments validation of plugin jars and web extension dirs"""

    def handle(self, args, discovered=()):
        with patch.object(main_module, "discovered_web_extension_dirs",
                          return_value=list(discovered)):
            return YamcsParser().handle_arguments(args)

    def test_missing_plugin_jar_rejected(self, tmp_path):
        args = make_args(tmp_path, yamcs_plugin_jars=[tmp_path / "missing.jar"])
        with pytest.raises(Exception, match="does not exist"):
            self.handle(args)

    def test_empty_plugin_jar_directory_warns(self, tmp_path, capsys):
        empty = tmp_path / "empty"
        empty.mkdir()
        args = self.handle(make_args(tmp_path, yamcs_plugin_jars=[empty]))
        assert args.yamcs_plugin_jars == [empty]
        assert "contains no *.jar files" in capsys.readouterr().err

    def test_explicit_extension_dir_must_exist(self, tmp_path):
        args = make_args(tmp_path, yamcs_web_extension_dirs=[tmp_path / "missing"])
        with pytest.raises(Exception, match="is not a directory"):
            self.handle(args)

    def test_explicit_extension_dir_rejects_whitespace(self, tmp_path):
        spaced = tmp_path / "has space"
        spaced.mkdir()
        args = make_args(tmp_path, yamcs_web_extension_dirs=[spaced])
        with pytest.raises(Exception, match="commas or whitespace"):
            self.handle(args)

    def test_discovered_extension_dirs_appended(self, tmp_path):
        discovered = tmp_path / "discovered"
        discovered.mkdir()
        args = self.handle(make_args(tmp_path), discovered=[discovered])
        assert args.yamcs_web_extension_dirs == [discovered]

    def test_bad_discovered_extension_dir_skipped(self, tmp_path, capsys):
        good = tmp_path / "good"
        good.mkdir()
        bad = tmp_path / "has space"
        bad.mkdir()
        args = self.handle(make_args(tmp_path), discovered=[bad, good])
        assert args.yamcs_web_extension_dirs == [good]
        assert "Skipping discovered web extension" in capsys.readouterr().err


    def test_secondary_dictionary_must_be_file(self, tmp_path):
        args = make_args(tmp_path, secondary_dictionary=[tmp_path / "missing.json"])
        with pytest.raises(Exception, match="is not a file"):
            self.handle(args)

    def test_more_bridge_arguments_than_secondaries_rejected(self, tmp_path):
        secondary = write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71)
        args = make_args(tmp_path, secondary_dictionary=[secondary],
                         secondary_bridge_arguments=["--communication-selection uart", "--communication-selection ip"])
        with pytest.raises(Exception, match="--secondary-bridge-arguments"):
            self.handle(args)

    def test_secondary_without_bridge_arguments_accepted(self, tmp_path):
        secondary = write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71)
        args = self.handle(make_args(tmp_path, secondary_dictionary=[secondary]))
        assert args.secondary_dictionary == [secondary]


class TestDeploymentName:
    """deployment_name mirrors the root space system name fprime-to-xtce generates"""

    def test_dots_become_underscores(self, tmp_path):
        assert deployment_name(write_dictionary(tmp_path / "d.json", "Ref.Ref", 68)) == "Ref_Ref"

    def test_missing_deployment_name_rejected(self, tmp_path):
        path = tmp_path / "d.json"
        path.write_text(json.dumps({"metadata": {}}))
        with pytest.raises(ValueError, match="deploymentName"):
            deployment_name(path)


def instance_config():
    """A yamcs.<instance>.yaml configuration as the launcher leaves it after configuring the primary links"""
    return {
        "services": [{"class": "org.yamcs.ProcessRunner", "args": {"command": ["fprime-yamcs-events"]}}],
        "dataLinks": [
            {"name": "UDP_TM_IN", "class": TM_FRAME_LINK, "port": 50000, "frameType": "TM", "spacecraftId": 68,
             "frameLength": 248, "errorDetection": "CRC16", "encryption": [{"spi": 1}],
             "virtualChannels": [{"vcId": 1, "service": "PACKET", "stream": "tm_realtime", "encryptionSpis": [1],
                                  "packetPreprocessorArgs": {"doNotArchiveChannelIds": [5]}}]},
            {"name": "UDP_TM_SPLIT_IN", "class": TM_PACKET_LINK, "stream": "tm_realtime", "port": 50002,
             "packetPreprocessorArgs": {"doNotArchiveChannelIds": [5]}},
            {"name": "UDP_TC_OUT", "class": TC_FRAME_LINK, "host": "localhost", "port": 50001, "spacecraftId": 68,
             "maxFrameLength": 248, "virtualChannels": [{"vcId": 1, "stream": "tc_realtime", "encryptionSpi": 1}]},
        ],
        "mdb": [{"type": "xtce", "args": {"file": "/tmp/mdb/fprime.xtce.xml"}}],
        "streamConfig": {
            "tm": [{"name": "tm_realtime", "processor": "realtime"}, {"name": "tm_dump"}],
            "tc": [{"name": "tc_realtime", "processor": "realtime"}],
            "event": ["events_realtime"],
        },
    }


class TestSecondarySpacecraft:
    """Each secondary dictionary gets its own space system, frame links, streams and processors"""

    def configure(self, tmp_path, config, secondaries, primary=None):
        primary = primary or write_dictionary(tmp_path / "flight.json", "Ref.Ref", 68, 248)
        with patch.object(main_module.subprocess, "run") as run:
            configure_secondary_spacecraft(config, tmp_path / "mdb", primary, secondaries, 50001, 50000, 50002)
        return run

    def test_ports_follow_the_stride(self):
        assert secondary_ports(1, 50001, 50000, 50002) == (50011, 50010, 50012)
        assert secondary_ports(2, 50001, 50000, 50002) == (50001 + 2 * SECONDARY_PORT_STRIDE,
                                                           50000 + 2 * SECONDARY_PORT_STRIDE,
                                                           50002 + 2 * SECONDARY_PORT_STRIDE)

    def test_secondary_xtce_converted_and_loaded(self, tmp_path):
        config = instance_config()
        ground = write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71, 1024)
        run = self.configure(tmp_path, config, [ground])
        xtce = tmp_path / "mdb" / "fprime-Ground_Ground.xtce.xml"
        run.assert_called_once_with([main_module.tool_path("fprime-to-xtce"), "-o", str(xtce), str(ground)], check=True)
        assert config["mdb"][-1] == {"type": "xtce", "args": {"file": str(xtce)}}

    def test_secondary_links_use_own_ports_scid_and_streams(self, tmp_path):
        config = instance_config()
        ground = write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71, 1024)
        self.configure(tmp_path, config, [ground])
        links = {link["name"]: link for link in config["dataLinks"]}
        tm = links["UDP_TM_IN_Ground_Ground"]
        assert (tm["class"], tm["port"], tm["spacecraftId"], tm["frameLength"]) == (TM_FRAME_LINK, 50010, 71, 1024)
        assert tm["virtualChannels"][0]["stream"] == "tm_Ground_Ground"
        tc = links["UDP_TC_OUT_Ground_Ground"]
        assert (tc["class"], tc["port"], tc["spacecraftId"], tc["maxFrameLength"]) == (TC_FRAME_LINK, 50011, 71, 1024)
        assert tc["virtualChannels"][0]["stream"] == "tc_Ground_Ground"
        split = links["UDP_TM_SPLIT_IN_Ground_Ground"]
        assert (split["class"], split["port"], split["stream"]) == (TM_PACKET_LINK, 50012, "tm_Ground_Ground")
        # The primary links are left as configured
        assert (links["UDP_TM_IN"]["port"], links["UDP_TM_IN"]["spacecraftId"]) == (50000, 68)

    def test_primary_only_settings_not_copied(self, tmp_path):
        config = instance_config()
        self.configure(tmp_path, config, [write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71)])
        links = {link["name"]: link for link in config["dataLinks"]}
        tm = links["UDP_TM_IN_Ground_Ground"]
        assert "encryption" not in tm and "encryptionSpis" not in tm["virtualChannels"][0]
        assert "packetPreprocessorArgs" not in tm["virtualChannels"][0]
        assert "encryptionSpi" not in links["UDP_TC_OUT_Ground_Ground"]["virtualChannels"][0]
        assert "packetPreprocessorArgs" not in links["UDP_TM_SPLIT_IN_Ground_Ground"]

    def test_streams_bound_to_space_systems(self, tmp_path):
        config = instance_config()
        self.configure(tmp_path, config, [write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71)])
        tm = {entry["name"]: entry for entry in config["streamConfig"]["tm"]}
        tc = {entry["name"]: entry for entry in config["streamConfig"]["tc"]}
        assert tm["tm_realtime"]["rootContainer"] == f"/Ref_Ref/{XTCE_ROOT_CONTAINER}"
        assert tm["tm_Ground_Ground"] == {"name": "tm_Ground_Ground", "processor": "realtime",
                                          "rootContainer": f"/Ground_Ground/{XTCE_ROOT_CONTAINER}"}
        assert tc["tc_realtime"]["tcPatterns"] == ["/Ref_Ref/.*"]
        assert tc["tc_Ground_Ground"] == {"name": "tc_Ground_Ground", "processor": "realtime",
                                          "tcPatterns": ["/Ground_Ground/.*"]}
        assert "rootContainer" not in tm["tm_dump"]

    def test_shipped_configuration_tc_section_reused(self, tmp_path):
        """The shipped configuration spells the TC section `TC`; no second `tc` key is added"""
        config = shipped_instance_config()
        self.configure(tmp_path, config, [write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71)])
        tc_keys = [key for key in config["streamConfig"] if key.lower() == "tc"]
        assert tc_keys == ["TC"]
        tc = {entry["name"]: entry for entry in config["streamConfig"]["TC"]}
        assert tc["tc_realtime"]["tcPatterns"] == ["/Ref_Ref/.*"]
        assert tc["tc_Ground_Ground"]["tcPatterns"] == ["/Ground_Ground/.*"]
        keys = list(yaml.safe_load(yaml.safe_dump(config))["streamConfig"])
        assert keys.index("TC") < keys.index("sqlFile")

    def test_secondary_processors_added(self, tmp_path):
        config = instance_config()
        ground = write_dictionary(tmp_path / "ground.json", "Ground.Ground", 71)
        self.configure(tmp_path, config, [ground])
        commands = [service["args"]["command"] for service in config["services"]
                    if service["class"] == "org.yamcs.ProcessRunner"]
        assert commands[0] == ["fprime-yamcs-events"]
        assert ["fprime-yamcs-events", "--dictionary", str(ground.resolve()),
                "--space-system", "Ground_Ground"] in commands
        assert ["fprime-yamcs-tlmchan", "--dictionary", str(ground.resolve()),
                "--space-system", "Ground_Ground", "--inject-port", "50012"] in commands
        for service in config["services"][1:]:
            assert service["args"]["restart"] == "always"

    def test_two_secondaries_get_distinct_ports(self, tmp_path):
        config = instance_config()
        self.configure(tmp_path, config, [write_dictionary(tmp_path / "a.json", "A.A", 71),
                                          write_dictionary(tmp_path / "b.json", "B.B", 72)])
        links = {link["name"]: link for link in config["dataLinks"]}
        assert links["UDP_TM_IN_A_A"]["port"] == 50010 and links["UDP_TM_IN_B_B"]["port"] == 50020
        assert links["UDP_TC_OUT_A_A"]["port"] == 50011 and links["UDP_TC_OUT_B_B"]["port"] == 50021

    def test_duplicate_deployment_name_rejected(self, tmp_path):
        with pytest.raises(Exception, match="deployment name"):
            self.configure(tmp_path, instance_config(), [write_dictionary(tmp_path / "g.json", "Ref.Ref", 71)])

    def test_duplicate_spacecraft_id_rejected(self, tmp_path):
        with pytest.raises(Exception, match="SpacecraftId"):
            self.configure(tmp_path, instance_config(), [write_dictionary(tmp_path / "g.json", "Ground.Ground", 68)])

    def test_missing_frame_link_rejected(self, tmp_path):
        config = instance_config()
        config["dataLinks"] = [link for link in config["dataLinks"] if link["class"] != TC_FRAME_LINK]
        with pytest.raises(Exception, match=TC_FRAME_LINK.replace(".", "\\.")):
            self.configure(tmp_path, config, [write_dictionary(tmp_path / "g.json", "Ground.Ground", 71)])

    def test_no_split_link_is_fine(self, tmp_path):
        config = instance_config()
        config["dataLinks"] = [link for link in config["dataLinks"] if link["class"] != TM_PACKET_LINK]
        self.configure(tmp_path, config, [write_dictionary(tmp_path / "g.json", "Ground.Ground", 71)])
        assert not any(link["name"].startswith("UDP_TM_SPLIT_IN") for link in config["dataLinks"])


class TestSecondaryCommBridges:
    """One fprime-comm-bridge per secondary with bridge arguments, on that secondary's YAMCS ports"""

    def args(self, tmp_path, **overrides):
        return make_args(tmp_path, udp_uplink_port=50001, udp_downlink_port=50000, udp_tm_inject_port=50002,
                         **overrides)

    def test_adapter_arguments_dictionary_and_ports(self, tmp_path):
        ground = tmp_path / "ground.json"
        arguments = secondary_comm_bridge_arguments(
            self.args(tmp_path), 1, ground, "--communication-selection uart --uart-device /dev/ttyACM1 --uart-baud 115200")
        assert arguments[:2] == ["--framing-selection", main_module.DEFAULT_FRAMING]
        assert contains_sequence(arguments, ["--communication-selection", "uart", "--uart-device", "/dev/ttyACM1",
                                             "--uart-baud", "115200"])
        assert contains_sequence(arguments, ["--dictionary", str(ground.resolve())])
        assert contains_sequence(arguments, ["--udp-fast-address", "127.0.0.1", "--udp-fast-send-port", "50010",
                                             "--udp-fast-bind-address", "127.0.0.1", "--udp-fast-recv-port", "50011"])

    def test_framing_selection_override_kept(self, tmp_path):
        arguments = secondary_comm_bridge_arguments(
            self.args(tmp_path), 2, tmp_path / "g.json", "--framing-selection tm-frame-aggregator --communication-selection ip")
        assert arguments.count("--framing-selection") == 1
        assert contains_sequence(arguments, ["--framing-selection", "tm-frame-aggregator"])
        assert contains_sequence(arguments, ["--udp-fast-send-port", "50020", "--udp-fast-bind-address", "127.0.0.1",
                                             "--udp-fast-recv-port", "50021"])

    def test_ground_side_options_dropped(self, tmp_path):
        arguments = secondary_comm_bridge_arguments(
            self.args(tmp_path), 1, tmp_path / "g.json", "--communication-selection ip --udp-fast-send-port 1 --ip-port 7")
        assert "1" not in arguments and contains_sequence(arguments, ["--ip-port", "7"])
        assert contains_sequence(arguments, ["--udp-fast-send-port", "50010"])

    def test_one_bridge_per_secondary_with_arguments(self, tmp_path):
        args = self.args(tmp_path, secondary_dictionary=[tmp_path / "a.json", tmp_path / "b.json"],
                         secondary_bridge_arguments=["--communication-selection ip"])
        with patch.object(main_module, "launch_process", return_value="process") as launch:
            assert launch_secondary_comm_bridges(args) == ["process"]
        command = launch.call_args.args[0]
        assert command[:len(main_module.BASE_MODULE_ARGUMENTS) + 1] == \
            main_module.BASE_MODULE_ARGUMENTS + ["fprime_gds.executables.comm_bridge"]
        assert contains_sequence(command, ["--dictionary", str((tmp_path / "a.json").resolve())])
        assert launch.call_args.kwargs["name"] == "fprime-comm-bridge[secondary 1]"

    def test_no_secondaries_launch_nothing(self, tmp_path):
        with patch.object(main_module, "launch_process") as launch:
            assert launch_secondary_comm_bridges(self.args(tmp_path)) == []
        launch.assert_not_called()


class TestGetDictionaryConstant:
    """get_dictionary_constant looks constants up by name"""

    def write_dictionary(self, tmp_path, constants):
        dictionary = tmp_path / "dictionary.json"
        dictionary.write_text(json.dumps({"constants": constants}))
        return dictionary

    def test_lookup_by_name(self, tmp_path):
        dictionary = self.write_dictionary(tmp_path, [
            {"qualifiedName": "ComCfg.SpacecraftId", "value": 68},
            {"qualifiedName": "Other", "value": 1},
            {"qualifiedName": "ComCfg.TmFrameFixedSize", "value": 1024},
        ])
        assert get_dictionary_constant(dictionary, "ComCfg.TmFrameFixedSize") == 1024
        assert get_dictionary_constant(dictionary, "ComCfg.SpacecraftId") == 68

    def test_missing_constant_rejected(self, tmp_path):
        dictionary = self.write_dictionary(tmp_path, [{"qualifiedName": "ComCfg.SpacecraftId", "value": 68}])
        with pytest.raises(ValueError, match="ComCfg.TmFrameFixedSize"):
            get_dictionary_constant(dictionary, "ComCfg.TmFrameFixedSize")


class TestAnchorRelativeMdbPaths:
    """anchor_relative_mdb_paths rewrites relative MDB file paths only"""

    def test_relative_path_anchored(self, tmp_path):
        config = {"mdb": [{"args": {"file": "mdb/fprime.xtce.xml"}}]}
        assert anchor_relative_mdb_paths(config, tmp_path) is True
        assert config["mdb"][0]["args"]["file"] == str((tmp_path / "mdb/fprime.xtce.xml").resolve())

    def test_absolute_path_untouched(self, tmp_path):
        absolute = str((tmp_path / "fprime.xtce.xml").resolve())
        config = {"mdb": [{"args": {"file": absolute}}]}
        assert anchor_relative_mdb_paths(config, tmp_path) is False
        assert config["mdb"][0]["args"]["file"] == absolute

    def test_no_mdb_section(self, tmp_path):
        assert anchor_relative_mdb_paths({}, tmp_path) is False


SHIPPED_CONFIG = Path(main_module.__file__).parent / "yamcs" / "src" / "main" / "yamcs"
CFDP_CLASS = "org.yamcs.cfdp.CfdpService"


def shipped_instance_config():
    """The instance configuration shipped with fprime-yamcs"""
    return yaml.safe_load((SHIPPED_CONFIG / "etc" / "yamcs.fprime-project.yaml").read_text())


def cfdp_args(config):
    """Arguments of the CFDP service of a configuration"""
    return [service for service in config["services"] if service.get("class") == CFDP_CLASS][0]["args"]


class TestConfigureCfdp:
    """configure_cfdp anchors the stream SQL file and applies the --yamcs-cfdp-* settings"""

    def test_shipped_defaults_match_fprime(self, tmp_path):
        config = shipped_instance_config()
        configure_cfdp(config, tmp_path)
        args = cfdp_args(config)
        assert args["inStream"] == "cfdp_in" and args["outStream"] == "cfdp_out"
        assert args["entityIdLength"] == 4 and args["sequenceNrLength"] == 4
        assert args["incomingBucket"] == "cfdpDown"
        assert args["localEntities"] == [{"name": "ground", "id": 100}]
        assert args["remoteEntities"] == [{"name": "fprime", "id": 42}]

    def test_shipped_sql_file_anchored_and_present(self, tmp_path):
        config = shipped_instance_config()
        configure_cfdp(config, SHIPPED_CONFIG)
        sql_file = Path(config["streamConfig"]["sqlFile"])
        assert sql_file.is_absolute() and sql_file.is_file()
        sql = sql_file.read_text()
        assert "create stream cfdp_in" in sql and "create stream cfdp_out" in sql
        assert "insert into tc_realtime" in sql

    def test_tc_stream_created_before_sql_file(self, tmp_path):
        """The launcher dumps sorted keys; the SQL file inserts into tc_realtime"""
        config = shipped_instance_config()
        configure_cfdp(config, tmp_path)
        keys = list(yaml.safe_load(yaml.safe_dump(config))["streamConfig"])
        tc_key = [key for key in keys if key.lower() == "tc"][0]
        assert keys.index(tc_key) < keys.index("sqlFile")

    def test_file_packet_service_unchanged(self, tmp_path):
        config = shipped_instance_config()
        configure_cfdp(config, tmp_path)
        file_services = [service for service in config["services"]
                         if service.get("class", "").endswith("FprimeFilePacketService")]
        assert len(file_services) == 1 and file_services[0]["args"]["fileApid"] == 3

    def test_overrides(self, tmp_path):
        config = shipped_instance_config()
        configure_cfdp(config, tmp_path, local_entity_id=7, remote_entity_id=9, entity_id_length=2,
                       sequence_length=8, bucket="products")
        args = cfdp_args(config)
        assert args["localEntities"][0] == {"name": "ground", "id": 7}
        assert args["remoteEntities"][0] == {"name": "fprime", "id": 9}
        assert args["entityIdLength"] == 2 and args["sequenceNrLength"] == 8
        assert args["incomingBucket"] == "products"

    def test_configuration_without_cfdp_untouched(self, tmp_path):
        config = {"services": [{"class": "org.yamcs.archive.ReplayServer"}], "streamConfig": {"tm": ["tm_realtime"]}}
        expected = yaml.safe_load(yaml.safe_dump(config))
        configure_cfdp(config, tmp_path, local_entity_id=7)
        assert config == expected
        configure_cfdp({}, tmp_path)


def parse_comm_args(*argv):
    """Parse launcher plugin and YAMCS arguments the way the launcher does, with a nominal dictionary path"""
    Plugins.system(LAUNCHER_PLUGIN_CATEGORIES)
    with patch.object(main_module, "discovered_web_extension_dirs", return_value=[]):
        with patch.object(sys, "argv", ["fprime-yamcs", *argv]):
            args, _ = ParserBase.parse_args([YamcsPluginArgumentParser, YamcsParser], "test")
    args.dictionary = DICTIONARY
    return args


def contains_sequence(arguments, expected):
    """True when the expected argument sequence appears contiguously in the arguments"""
    return any(arguments[i:i + len(expected)] == expected for i in range(len(arguments)))


class TestSecondaryArguments:
    """--secondary-dictionary / --secondary-bridge-arguments take any number of entries, as several values or
    repeated flags, in order"""

    @staticmethod
    def dictionaries(tmp_path, *names):
        paths = [tmp_path / name for name in names]
        for path in paths:
            path.write_text("{}")
        return paths

    def test_several_dictionaries_after_one_flag(self, tmp_path):
        a, b, c = self.dictionaries(tmp_path, "a.json", "b.json", "c.json")
        args = parse_comm_args("--secondary-dictionary", str(a), str(b), str(c))
        assert args.secondary_dictionary == [a, b, c]

    def test_repeated_flags_accumulate_in_order(self, tmp_path):
        a, b, c = self.dictionaries(tmp_path, "a.json", "b.json", "c.json")
        args = parse_comm_args("--secondary-dictionary", str(a), "--secondary-dictionary", str(b), str(c),
                               "--secondary-bridge-arguments", "--uart-device /dev/ttyA",
                               "--secondary-bridge-arguments", "--uart-device /dev/ttyB")
        assert args.secondary_dictionary == [a, b, c]
        assert args.secondary_bridge_arguments == ["--uart-device /dev/ttyA", "--uart-device /dev/ttyB"]

    def test_defaults_empty(self):
        args = parse_comm_args()
        assert args.secondary_dictionary == []
        assert args.secondary_bridge_arguments == []


class TestCommBridgeAutostart:
    """The launcher bridges every communication adapter other than udp through fprime-comm-bridge"""

    def test_default_selection_is_tcp_fast_server_on_gds_port(self):
        args = parse_comm_args()
        assert args.communication_selection == "tcp-fast-server"
        assert args.tcp_fast_port == 50000
        assert needs_comm_bridge(args.communication_selection) is True

    def test_udp_selection_needs_no_bridge(self):
        args = parse_comm_args("--communication-selection", "udp")
        assert needs_comm_bridge(args.communication_selection) is False

    @pytest.mark.parametrize("selection", ["tcp-fast-server", "tcp-fast-client", "ip", "uart"])
    def test_non_udp_selection_needs_bridge(self, selection):
        assert needs_comm_bridge(selection) is True

    def test_none_selection_needs_no_bridge(self):
        assert needs_comm_bridge("none") is False

    def test_launcher_exposes_only_communication_plugins(self):
        args = parse_comm_args()
        assert not hasattr(args, "framing_selection")

    def test_default_bridge_arguments(self):
        arguments = comm_bridge_arguments(parse_comm_args())
        assert arguments[:2] == ["--communication-selection", "tcp-fast-server"]
        for expected in (["--tcp-fast-port", "50000"],
                         ["--framing-selection", "tm-frame-aggregator"],
                         ["--dictionary", str(DICTIONARY)],
                         ["--udp-fast-address", "127.0.0.1", "--udp-fast-send-port", "50000"],
                         ["--udp-fast-bind-address", "127.0.0.1", "--udp-fast-recv-port", "50001"]):
            assert contains_sequence(arguments, expected), expected
        assert arguments[-8:] == ["--udp-fast-address", "127.0.0.1", "--udp-fast-send-port", "50000",
                                  "--udp-fast-bind-address", "127.0.0.1", "--udp-fast-recv-port", "50001"]

    def test_bridge_arguments_carry_tcp_fast_options(self):
        args = parse_comm_args("--communication-selection", "tcp-fast-client", "--tcp-fast-address", "10.0.0.7",
                               "--tcp-fast-port", "50123", "--udp-downlink-port", "60000")
        arguments = comm_bridge_arguments(args)
        for expected in (["--communication-selection", "tcp-fast-client"], ["--tcp-fast-address", "10.0.0.7"],
                         ["--tcp-fast-port", "50123"], ["--udp-fast-send-port", "60000"],
                         ["--udp-fast-recv-port", "50001"]):
            assert contains_sequence(arguments, expected), expected

    def test_bridge_arguments_reproduce_adapter_and_yamcs_ports(self):
        args = parse_comm_args("--communication-selection", "ip", "--ip-port", "50050", "--ip-client",
                               "--udp-downlink-port", "60000", "--udp-uplink-port", "60001")
        arguments = comm_bridge_arguments(args)
        for expected in (["--communication-selection", "ip"], ["--ip-port", "50050"], ["--ip-client"],
                         ["--framing-selection", "tm-frame-aggregator"],
                         ["--udp-fast-address", "127.0.0.1", "--udp-fast-send-port", "60000"],
                         ["--udp-fast-bind-address", "127.0.0.1", "--udp-fast-recv-port", "60001"]):
            assert contains_sequence(arguments, expected), expected

    def test_bridge_arguments_carry_uart_options(self):
        args = parse_comm_args("--communication-selection", "uart", "--uart-device", "/dev/ttyUSB3",
                               "--uart-baud", "115200")
        arguments = comm_bridge_arguments(args)
        assert arguments[:2] == ["--communication-selection", "uart"]
        assert arguments[arguments.index("--uart-device") + 1] == "/dev/ttyUSB3"
        assert arguments[arguments.index("--uart-baud") + 1] == "115200"

    def test_bridge_ground_options_forwarded_once(self):
        """The launcher's reproduced udp-fast defaults must not precede the bridge's explicit ground options"""
        arguments = comm_bridge_arguments(parse_comm_args("--udp-downlink-port", "60000"))
        for option in ("--udp-fast-address", "--udp-fast-send-port", "--udp-fast-bind-address",
                       "--udp-fast-recv-port"):
            assert arguments.count(option) == 1, option
        assert "--udp-fast-allowed-source" not in arguments
        assert arguments[arguments.index("--udp-fast-send-port") + 1] == "60000"

    def test_without_options_drops_option_and_values(self):
        arguments = ["--communication-selection", "uart", "--udp-fast-allowed-source", "10.0.0.1", "10.0.0.2",
                     "--uart-baud", "9600", "--udp-fast-send-port", "50000", "--ip-client"]
        assert without_options(arguments, "--udp-fast-") == ["--communication-selection", "uart", "--uart-baud",
                                                              "9600", "--ip-client"]

    def test_udp_fast_selection_rejected(self):
        with pytest.raises(Exception, match="YAMCS-side adapter"):
            check_communication_selection("udp-fast")

    @pytest.mark.parametrize("selection", ["udp", "none", "tcp-fast-server", "uart"])
    def test_other_selections_accepted(self, selection):
        check_communication_selection(selection)

    def test_ip_port_colliding_with_yamcs_rejected(self):
        args = parse_comm_args("--communication-selection", "ip", "--ip-port", "50001")
        with pytest.raises(Exception, match="collides with YAMCS --udp-uplink-port"):
            check_comm_bridge_ports(args)

    def test_distinct_ip_port_accepted(self):
        check_comm_bridge_ports(parse_comm_args("--communication-selection", "ip", "--ip-port", "50050"))

    def test_tcp_fast_port_may_match_yamcs_udp_port(self):
        """TCP and UDP port spaces are disjoint, so the default TCP 50000 coexists with the UDP TM intake on 50000"""
        check_comm_bridge_ports(parse_comm_args())

    @pytest.mark.parametrize("argv, expected", [
        ([], ("127.0.0.1", 50000)),
        (["--tcp-fast-address", "192.168.1.5", "--tcp-fast-port", "50123"], ("192.168.1.5", 50123)),
        (["--communication-selection", "ip", "--ip-address", "192.168.1.5", "--ip-port", "50050"],
         ("192.168.1.5", 50050)),
    ])
    def test_deployment_app_connects_to_hosting_adapter(self, argv, expected):
        args = parse_comm_args(*argv)
        with patch.object(main_module, "launch_app") as launch:
            launch_deployment_app(args)
        assert launch.call_args.args == (args, expected)

    @pytest.mark.parametrize("noapp, app, launched", [
        (False, Path("bin/Deployment"), True),
        (True, "bin/Deployment", False),  # --no-app with an app named in fprime-gds.yml: left as text
        (True, None, False),
        (False, None, False),
        (False, "", False),
    ])
    def test_no_app_overrides_a_named_app(self, noapp, app, launched):
        args = Namespace(noapp=noapp, app=app)
        assert deployment_app_launchers(args) == ([launch_deployment_app] if launched else [])

    def test_sdls_key_file_does_not_alter_deployment_arguments(self, tmp_path):
        """The key file configures YAMCS only; the deployment's -k comes from --application-arguments"""
        key_file = tmp_path / "sdls.key"
        key_file.write_bytes(bytes(32))
        args = parse_comm_args("--communication-selection", "udp", "--yamcs-sdls-key-file", str(key_file))
        args.application_arguments = None
        with patch.object(main_module, "launch_app") as launch:
            launch_deployment_app(args)
        assert args.application_arguments is None
        assert launch.call_args.args == (args, None)

    def test_launch_runs_comm_module(self):
        args = parse_comm_args("--communication-selection", "ip", "--ip-port", "50050")
        with patch.object(main_module, "launch_process") as launch:
            launch_comm_bridge(args)
        command = launch.call_args.args[0]
        assert command[:4] == [sys.executable, "-u", "-m", "fprime_gds.executables.comm_bridge"]
        assert command[4:] == comm_bridge_arguments(args)
        assert launch.call_args.kwargs["name"] == "fprime-comm-bridge[ip]"


class TestMavenFallback:
    """launch_yamcs_maven rejects unsupported configurations before launching"""

    def test_plugin_jars_rejected(self, tmp_path):
        args = make_args(tmp_path)
        with pytest.raises(Exception, match="--yamcs-plugin-jars is not supported"):
            launch_yamcs_maven(args, {}, [], [tmp_path / "plugin.jar"], Exception("reason"))

    def test_missing_maven_rejected(self, tmp_path):
        args = make_args(tmp_path)
        with patch.object(main_module.shutil, "which", return_value=None):
            with pytest.raises(Exception, match="install Maven"):
                launch_yamcs_maven(args, {}, [], [], Exception("reason"))


class PlainApp(GdsApp):
    """gds_app plugin that does not use the standard GDS pipeline (e.g. one sitting in the communication path)"""

    def __init__(self, namespace=None):
        super().__init__()

    @classmethod
    def get_name(cls):
        return "plain-app"

    def get_process_invocation(self, namespace=None):
        return ["plain-app"]


class PipelineApp(GdsStandardApp):
    """gds_app plugin built on the standard GDS pipeline"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    @classmethod
    def get_name(cls):
        return "pipeline-app"

    def start(self, pipeline):
        pass


class Function(GdsFunction):
    """gds_function plugin recording the namespace it is run with"""
    ran_with = []

    def run(self, parsed_args):
        Function.ran_with.append(parsed_args)


def parse_plugin_args(tmp_path, *argv):
    """Parse launcher arguments and complete them the way main() does before the plugins are launched"""
    args = parse_comm_args(*argv)
    args.yamcs_config_dir = tmp_path
    args.yamcs_events_instance = "fprime-project"
    args.logs = str(tmp_path)
    return args


def feature_classes(apps=(), functions=()):
    """Stand-in for the plugin system's enabled start-up plugin classes"""
    return lambda category: list({"gds_app": apps, "gds_function": functions}[category])


requires_data_transport = pytest.mark.skipif(not supports_data_transport(),
                                             reason="fprime-gds without the data_transport plugin category")


class TestGdsPlugins:
    """The launcher starts the gds_app and gds_function start-up plugins with YAMCS as their data transport"""

    def test_launcher_loads_start_up_plugin_categories(self):
        assert LAUNCHER_PLUGIN_CATEGORIES == ["communication", "gds_app", "gds_function"]
        assert hasattr(parse_comm_args(), "disable_custom_data_handlers_app")

    def test_start_up_plugin_can_be_disabled(self):
        assert parse_comm_args("--disable-custom-data-handlers-app").disable_custom_data_handlers_app is True

    def test_built_in_data_handler_host_skipped_without_data_handlers(self):
        with patch.object(Plugins.system(), "get_feature_classes", feature_classes(apps=[CustomDataHandlers])), \
             patch.object(Plugins, "get_plugins", return_value=[]):
            assert gds_plugin_classes("gds_app") == []

    def test_built_in_data_handler_host_kept_with_data_handlers(self):
        with patch.object(Plugins.system(), "get_feature_classes", feature_classes(apps=[CustomDataHandlers])), \
             patch.object(Plugins, "get_plugins", return_value=[object()]), \
             patch.object(main_module, "supports_data_transport", return_value=True):
            assert gds_plugin_classes("gds_app") == [CustomDataHandlers]

    def test_pipeline_plugin_skipped_without_data_transport_category(self, capsys):
        with patch.object(Plugins.system(), "get_feature_classes", feature_classes(apps=[PipelineApp, PlainApp])), \
             patch.object(main_module, "supports_data_transport", return_value=False):
            assert gds_plugin_classes("gds_app") == [PlainApp]
        assert "Not launching gds_app plugin 'pipeline-app'" in capsys.readouterr().err

    def test_nothing_launched_without_plugins(self, tmp_path):
        """No plugin to launch: no namespace is built, YAMCS is not waited for, nothing is started"""
        with patch.object(main_module, "gds_plugin_classes", return_value=[]), \
             patch.object(main_module, "plugin_namespace") as namespace, \
             patch.object(main_module, "wait_for_yamcs") as wait, \
             patch.object(main_module, "launch_plugin") as launch:
            launch_gds_plugins(parse_plugin_args(tmp_path), None)
        assert not namespace.called and not wait.called and not launch.called

    def test_plain_app_launched_without_waiting_for_yamcs(self, tmp_path):
        args = parse_plugin_args(tmp_path)
        with patch.object(main_module, "gds_plugin_classes", feature_classes(apps=[PlainApp])), \
             patch.object(main_module, "wait_for_yamcs") as wait, \
             patch.object(main_module, "launch_plugin") as launch:
            launch_gds_plugins(args, None)
        assert not wait.called
        namespace, instance = launch.call_args.args
        assert isinstance(instance, PlainApp)
        assert namespace is not args
        assert namespace.communication_selection == "tcp-fast-server" and namespace.tcp_fast_port == 50000
        assert namespace.dictionary == DICTIONARY and namespace.logs == str(tmp_path)

    @requires_data_transport
    def test_pipeline_app_and_function_launched_after_yamcs_runs(self, tmp_path):
        order = []
        Function.ran_with.clear()
        process = object()
        with patch.object(main_module, "gds_plugin_classes",
                          feature_classes(apps=[PipelineApp, PlainApp], functions=[Function])), \
             patch.object(main_module, "wait_for_yamcs", side_effect=lambda *_: order.append("wait")) as wait, \
             patch.object(main_module, "launch_plugin",
                          side_effect=lambda _, instance: order.append(instance.get_name())):
            launch_gds_plugins(parse_plugin_args(tmp_path), process)
        assert order == ["plain-app", "wait", "pipeline-app"]
        assert wait.call_args.args[1] is process
        assert [namespace.data_transport_selection for namespace in Function.ran_with] == ["yamcs"]

    @requires_data_transport
    def test_namespace_selects_yamcs_transport_of_this_launch(self, tmp_path):
        (tmp_path / "etc").mkdir()
        (tmp_path / "etc" / "yamcs.yaml").write_text(
            "services:\n  - class: org.yamcs.http.HttpServer\n    args:\n      port: 8123\n")
        args = parse_plugin_args(tmp_path)
        namespace = plugin_namespace(args)
        assert args.data_transport_selection is None
        assert namespace.data_transport_selection == "yamcs"
        assert namespace.yamcs_url == "http://127.0.0.1:8123"
        assert namespace.yamcs_instance == "fprime-project"
        assert namespace.yamcs_processor is None
        assert namespace.connection_uri == "yamcs://127.0.0.1:8123"
        assert namespace.connection_transport.func.get_name() == "yamcs"
        assert namespace.connection_transport.keywords["yamcs_instance"] == "fprime-project"

    @requires_data_transport
    def test_namespace_keeps_explicit_yamcs_options(self, tmp_path):
        namespace = plugin_namespace(parse_plugin_args(
            tmp_path, "--yamcs-url", "https://user:secret@yamcs.example:8443", "--yamcs-instance", "other",
            "--yamcs-processor", "replay"))
        assert namespace.data_transport_selection == "yamcs"
        assert namespace.yamcs_url == "https://user:secret@yamcs.example:8443"
        assert (namespace.yamcs_instance, namespace.yamcs_processor) == ("other", "replay")

    @requires_data_transport
    def test_namespace_keeps_explicit_transport_selection(self, tmp_path):
        namespace = plugin_namespace(parse_plugin_args(tmp_path, "--data-transport-selection", "zmq"))
        assert namespace.data_transport_selection == "zmq"
        assert namespace.yamcs_instance is None
        with patch.object(main_module, "gds_plugin_classes", feature_classes(apps=[PipelineApp])), \
             patch.object(main_module, "wait_for_yamcs") as wait, patch.object(main_module, "launch_plugin"):
            launch_gds_plugins(parse_plugin_args(tmp_path, "--data-transport-selection", "zmq"), None)
        assert not wait.called

    @requires_data_transport
    def test_pipeline_app_invocation_carries_yamcs_transport(self, tmp_path):
        namespace = plugin_namespace(parse_plugin_args(tmp_path))
        with patch.object(main_module, "gds_plugin_classes", feature_classes(apps=[PipelineApp])), \
             patch.object(main_module, "wait_for_yamcs"), \
             patch("fprime_gds.executables.run_deployment.launch_process") as launch:
            launch_gds_plugins(parse_plugin_args(tmp_path), None)
        command = launch.call_args.args[0]
        for expected in (["--data-transport-selection", "yamcs"], ["--yamcs-url", namespace.yamcs_url],
                         ["--yamcs-instance", "fprime-project"], ["--dictionary", str(DICTIONARY)]):
            assert contains_sequence(command, expected), expected
        assert (tmp_path / "pipeline-app").is_dir()

    def test_namespace_unchanged_without_data_transport_category(self, tmp_path):
        args = parse_plugin_args(tmp_path)
        with patch.object(main_module, "supports_data_transport", return_value=False):
            namespace = plugin_namespace(args)
        assert namespace is not args and vars(namespace) == vars(args)

    @pytest.mark.parametrize("argv, expected", [
        ([], "connect:127.0.0.1:50000"),
        (["--tcp-fast-address", "192.168.1.5", "--tcp-fast-port", "50123"], "connect:192.168.1.5:50123"),
        (["--communication-selection", "ip", "--ip-port", "50050"], "connect:127.0.0.1:50050"),
        (["--communication-selection", "udp"], None),
    ])
    def test_namespace_locates_bridge_tcp_server(self, tmp_path, argv, expected):
        """A plugin in the communication path (fprime-link-emulator) finds the bridge's TCP server as fprime-gds's"""
        gds_plugin = pytest.importorskip("fprime_link_emulator.gds_plugin")
        with patch.object(main_module, "supports_data_transport", return_value=False):
            assert gds_plugin.ground_endpoint(plugin_namespace(parse_plugin_args(tmp_path, *argv))) == expected


class FakeResponse:
    """urlopen() response of the YAMCS instances API"""

    def __init__(self, instances):
        self.instances = instances

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, *_):
        return json.dumps({"instances": self.instances}).encode()


class FakeProcess:
    """Launched process with a fixed poll() result"""

    def __init__(self, returncode=None):
        self.returncode = returncode

    def poll(self):
        return self.returncode


class TestWaitForYamcs:
    """wait_for_yamcs blocks until the instance of the plugins runs"""
    NAMESPACE = Namespace(yamcs_url="http://user:secret@127.0.0.1:8090", yamcs_instance="fprime-project")

    def wait(self, responses, process=None):
        with patch.object(main_module.urllib.request, "urlopen", side_effect=responses) as urlopen, \
             patch.object(main_module.time, "sleep"):
            wait_for_yamcs(self.NAMESPACE, process or FakeProcess())
        return urlopen

    def test_returns_once_instance_runs(self, capsys):
        urlopen = self.wait([
            OSError("connection refused"),
            FakeResponse([{"name": "fprime-project", "state": "INITIALIZING"}]),
            FakeResponse([{"name": "other", "state": "RUNNING"}, {"name": "fprime-project", "state": "RUNNING"}]),
        ])
        assert urlopen.call_count == 3
        assert urlopen.call_args.args[0] == "http://127.0.0.1:8090/api/instances"
        assert "secret" not in capsys.readouterr().out

    def test_authenticating_server_is_running(self):
        error = main_module.urllib.error.HTTPError("http://127.0.0.1:8090", 401, "Unauthorized", None, None)
        assert self.wait([error]).call_count == 1

    def test_yamcs_exit_ends_wait(self):
        with pytest.raises(Exception, match="YAMCS exited"):
            self.wait([], FakeProcess(returncode=1))

    def test_timeout_warns_and_returns(self, capsys):
        with patch.object(main_module, "YAMCS_READY_TIMEOUT_SECONDS", 0):
            assert self.wait([]).call_count == 0
        assert "launching GDS plugins anyway" in capsys.readouterr().err


class TestCfdpArguments:
    """--yamcs-cfdp-* arguments default to the configuration's values"""

    def test_defaults(self):
        args = parse_comm_args()
        assert args.yamcs_cfdp_local_entity_id is None and args.yamcs_cfdp_remote_entity_id is None
        assert args.yamcs_cfdp_entity_id_length is None and args.yamcs_cfdp_sequence_length is None
        assert args.yamcs_cfdp_bucket is None

    def test_overrides(self):
        args = parse_comm_args("--yamcs-cfdp-local-entity-id", "7", "--yamcs-cfdp-remote-entity-id", "9",
                               "--yamcs-cfdp-entity-id-length", "2", "--yamcs-cfdp-sequence-length", "8",
                               "--yamcs-cfdp-bucket", "products")
        assert (args.yamcs_cfdp_local_entity_id, args.yamcs_cfdp_remote_entity_id) == (7, 9)
        assert (args.yamcs_cfdp_entity_id_length, args.yamcs_cfdp_sequence_length) == (2, 8)
        assert args.yamcs_cfdp_bucket == "products"
