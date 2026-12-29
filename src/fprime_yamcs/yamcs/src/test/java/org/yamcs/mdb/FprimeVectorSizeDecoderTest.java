package org.yamcs.mdb;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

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
        String file = FprimeVectorSizeDecoderTest.class.getResource("/nested-vectors.xml").getPath();
        mdb = MdbFactory.createInstance(
                List.of(YConfiguration.wrap(Map.of("type", "xtce", "args", Map.of("file", file)))), false, false);
    }

    private static ContainerProcessingResult process(int... bytes) {
        byte[] packet = new byte[bytes.length];
        for (int i = 0; i < bytes.length; i++) {
            packet[i] = (byte) bytes[i];
        }
        XtceTmExtractor extractor = new XtceTmExtractor(mdb);
        extractor.provideAll();
        return extractor.processPacket(packet, 0, 0, 0, mdb.getSequenceContainer("/Test/Packet"));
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
            // One vector in some rounds is above the maximum size of 3
            int oversized = random.nextInt(5) == 0 ? random.nextInt(vectors.length) : -1;
            List<Integer> packet = new ArrayList<>();
            for (int i = 0; i < vectors.length; i++) {
                int size = i == oversized ? 4 + random.nextInt(0xFFFC) : random.nextInt(4);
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
                assertNotNull(result.exception, context);
                assertNull(value(result, "vectors"), context);
            } else {
                assertNull(result.exception, context);
                assertVectors(vectors, after, result, context);
            }
        }
    }

    private static void assertVectors(int[][] expected, int after, ContainerProcessingResult result, String context) {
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
            assertNotNull(result.exception);
            assertTrue(result.exception.getMessage().contains("exceeds the maximum size 3"),
                    result.exception.getMessage());
            assertNull(value(result, "vectors"));
        }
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
