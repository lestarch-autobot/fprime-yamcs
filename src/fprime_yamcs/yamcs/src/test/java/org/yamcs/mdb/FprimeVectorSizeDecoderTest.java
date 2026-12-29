package org.yamcs.mdb;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Random;

import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.yamcs.YConfiguration;
import org.yamcs.parameter.AggregateValue;
import org.yamcs.parameter.ArrayValue;
import org.yamcs.parameter.ParameterValue;

class FprimeVectorSizeDecoderTest {

    private static Mdb mdb;

    @BeforeAll
    static void loadMdb() throws Exception {
        YConfiguration.setupTest(null);
        String file = Path.of(FprimeVectorSizeDecoderTest.class.getResource("/nested-vectors.xml").toURI()).toString();
        mdb = MdbFactory.createInstance(
                List.of(YConfiguration.wrap(Map.of("type", "xtce", "args", Map.of("file", file)))), false, false);
    }

    private static ContainerProcessingResult process(int... bytes) {
        return process("Packet", 0, bytes);
    }

    private static ContainerProcessingResult process(String container, long time, int... bytes) {
        byte[] packet = new byte[bytes.length];
        for (int i = 0; i < bytes.length; i++) {
            packet[i] = (byte) bytes[i];
        }
        XtceTmExtractor extractor = new XtceTmExtractor(mdb);
        extractor.provideAll();
        return extractor.processPacket(packet, time, time, 0, mdb.getSequenceContainer("/Test/" + container));
    }

    private static ParameterValue value(ContainerProcessingResult result, String name) {
        return result.getParameterResult().getFirstInserted(mdb.getParameter("/Test/" + name));
    }

    @Test
    void eachVectorIsSizedByItsOwnSize() {
        ContainerProcessingResult result = process(0, 2, 10, 11, 0, 0, 0, 3, 20, 21, 22, 0, 1, 30, 99);

        assertVectors(new int[][] { { 10, 11 }, {}, { 20, 21, 22 }, { 30 } }, 99, result, "");
    }

    /** The seed is new for each run and part of each failure. Set FPRIME_YAMCS_TEST_SEED to it to repeat the run. */
    @Test
    void randomVectors() {
        String configured = System.getenv("FPRIME_YAMCS_TEST_SEED");
        long seed = configured == null || configured.isEmpty() ? System.nanoTime() : Long.parseLong(configured);
        Random random = new Random(seed);
        for (int round = 0; round < 500; round++) {
            String context = "FPRIME_YAMCS_TEST_SEED=" + seed + ", round " + round;
            int[][] vectors = new int[4][];
            // One vector in some rounds is above the maximum size of 3, by one in half of those
            int oversized = random.nextInt(5) == 0 ? random.nextInt(vectors.length) : -1;
            List<Integer> packet = new ArrayList<>();
            for (int i = 0; i < vectors.length; i++) {
                int size = i != oversized ? random.nextInt(4) : random.nextBoolean() ? 4 : 4 + random.nextInt(0xFFFC);
                packet.add(size >> 8);
                packet.add(size & 0xFF);
                vectors[i] = random.ints(Math.min(size, 10), 0, 256).toArray();
                for (int item : vectors[i]) {
                    packet.add(item);
                }
            }
            int after = random.nextInt(256);
            packet.add(after);

            ContainerProcessingResult result = process(packet.stream().mapToInt(Integer::intValue).toArray());
            if (oversized >= 0) {
                assertSizeRejected(result, context);
            } else {
                assertNull(result.exception, context);
                assertVectors(vectors, after, result, context);
            }
        }
    }

    private static void assertSizeRejected(ContainerProcessingResult result, String context) {
        assertNotNull(result.exception, context);
        assertTrue(result.exception.getMessage().contains("exceeds the maximum size 3"),
                () -> context + ": " + result.exception.getMessage());
        assertNull(value(result, "vectors"), context);
    }

    /** Empty vectors are expected here as this is extraction alone: the parameter archive refuses them later. */
    private static void assertVectors(int[][] expected, int after, ContainerProcessingResult result, String context) {
        assertNotNull(value(result, "vectors"), context);
        ArrayValue vectors = (ArrayValue) value(result, "vectors").getEngValue();
        for (int i = 0; i < expected.length; i++) {
            AggregateValue vector = (AggregateValue) vectors.getElementValue(i);
            assertEquals(Integer.toString(expected[i].length), vector.getMemberValue("size").getStringValue(), context);
            ArrayValue items = (ArrayValue) vector.getMemberValue("items");
            assertEquals(expected[i].length, items.flatLength(), context);
            for (int j = 0; j < expected[i].length; j++) {
                assertEquals(expected[i][j], items.getElementValue(j).getUint32Value(), context);
            }
        }
        // The item after the vectors is read from the right offset
        assertEquals(after, value(result, "after").getEngValue().getUint32Value(), context);
    }

    @Test
    void sizeIsPublishedOnceHoldingTheLastSize() {
        ContainerProcessingResult result = process(0, 2, 10, 11, 0, 1, 20, 0, 3, 30, 31, 32, 0, 1, 40, 99);

        assertEquals(1, result.getParameterResult().count(mdb.getParameter("/Test/fprime_vector_size")));
        assertEquals(1, value(result, "fprime_vector_size").getEngValue().getSint64Value());
    }

    @Test
    void sizeAboveMaximumIsRejected() {
        for (int[] packet : new int[][] { { 0, 4, 1, 2, 3, 4 }, { 0xFF, 0xFF, 1, 2, 3, 4 } }) {
            ContainerProcessingResult result = process(packet);
            assertSizeRejected(result, "");
        }
    }

    @Test
    void size64BitsIsUnsigned() {
        ContainerProcessingResult result = process("Packet64", 1234, 0, 0, 0, 0, 0, 0, 0, 2, 10, 11, 99);
        AggregateValue vector = (AggregateValue) value(result, "vector64").getEngValue();
        assertEquals("2", vector.getMemberValue("size").getStringValue());
        assertEquals(2, ((ArrayValue) vector.getMemberValue("items")).flatLength());
        assertEquals(99, value(result, "after").getEngValue().getUint32Value());

        ParameterValue size = value(result, "fprime_vector_size");
        assertEquals(2, size.getRawValue().getSint64Value());
        assertEquals(1234, size.getGenerationTime());
        assertEquals(1234, size.getAcquisitionTime());

        // Negative if read as signed, thus below the maximum
        assertSizeRejected(process("Packet64", 0, 0x80, 0, 0, 0, 0, 0, 0, 1, 10, 99), "");
    }

    @Test
    void argumentsAreRequired() {
        for (Map<String, Object> args : List.<Map<String, Object>> of(
                Map.of(), Map.of("parameter", "/Test/fprime_vector_size"), Map.of("max", 3),
                Map.of("parameter", "/Test/fprime_vector_size", "max", "3"))) {
            assertThrows(IllegalArgumentException.class, () -> new FprimeVectorSizeDecoder(null, null, args));
        }
    }
}
